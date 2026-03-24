import matplotlib.cm as cm
import matplotlib.colors as mcolors
import matplotlib.pyplot as plt
import seaborn as sns
import streamlit as st
import util
from components import (categorical_selector, database_selector, gene_selector,
                        numerical_selector, showplot)

import antclient

client = antclient.AnthiveClient()  # Auto-detects from environment or browser location

with st.sidebar:
    databases = client.get_databases()
    # Filter databases with embeddings (check if embeddings dict exists and is not empty)
    db2 = [x for x in databases
        if x.get('embeddings') and len(x.get('embeddings', {})) > 0]
    db = database_selector(client, databases=db2)

    # Get embeddings dict from new API format
    embeddings = client.get_embeddings(db['id'])
    # embeddings is now a dict like {"X_umap": {"name": "Umap", "dimensions": 2}}
    emname = {key: info['name'] for key, info in embeddings.items()}
    emb_name = util.p_selectbox(
        'Embedding',
        options=list(embeddings.keys()),
        key='emb', default_value='X_umap',
        format_func=lambda x: emname.get(x, x))


data = client.get_embedding_data(
    db['id'], emb_name, format='dataframe')
data = data.set_index(data.columns[0])


ekey0 = data.columns[-2]
ekey1 = data.columns[-1]

with st.sidebar:
    colorby = util.p_selectbox(
        "Color by", key='colby',
        options=['Gene', 'Numerical', 'Categorical']
    )


colorfield: str = ""
if colorby == 'Gene':
    with st.sidebar:
        colorfield = gene_selector(client, db)
    gd = client.get_cells(
        db['id'], genes=[colorfield], format='dataframe' )
elif colorby == 'Categorical':
    with st.sidebar:
        colorfield = categorical_selector(client, db)
    gd = client.get_cells(
        db['id'], metadata=[colorfield], format='dataframe')
elif colorby == 'Numerical':
    with st.sidebar:
        colorfield = numerical_selector(client, db)
    gd = client.get_cells(
        db['id'], metadata=[colorfield],
        format='dataframe')
else:
    st.stop()


gd = gd.set_index(gd.columns[0])
data[colorfield] = gd


def plotfunc(ax):
    kwargs = dict(x=ekey0, y=ekey1, linewidth=0, ax=ax,
                  hue=colorfield)

    _CONT_CMAPS = ['viridis', 'plasma', 'magma', 'inferno', 'cividis',
                   'mako', 'rocket', 'Blues', 'Reds', 'YlOrRd', 'RdBu_r']
    _SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']

    with st.expander("Plot Tweaks", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            kwargs['s'] = util.p_number_input(
                'Point size', value=3, min_value=1,
                max_value=100, key='ps')
            sn_style = util.p_selectbox(
                'Figure style', options=_SNS_STYLES,
                key='snstyle', default_value='ticks')
        with c2:
            kwargs['alpha'] = util.p_number_input(
                'Alpha', key='a', value=0.9, max_value=1.0,
                min_value=0.0)
            font_scale = util.p_number_input(
                'Font scale', key='fs', value=1.0,
                min_value=0.5, max_value=3.0)

        if colorby in ['Gene', 'Numerical']:
            cont_cmap = util.p_selectbox(
                'Colormap', options=_CONT_CMAPS,
                key='cmap', default_value='viridis')
        else:
            cont_cmap = 'viridis'

    sns.set_theme(style=sn_style, font_scale=font_scale * 0.9)

    if colorby in ['Gene', 'Numerical']:
        norm = mcolors.Normalize(
            vmin=data[colorfield].quantile(0.05),
            vmax=data[colorfield].quantile(0.95))
        kwargs['palette'] = cont_cmap
        kwargs['legend'] = False
        kwargs['norm'] = norm
        sm = cm.ScalarMappable(cmap=cont_cmap, norm=norm)
        sm.set_array([])

    sns.scatterplot(data, **kwargs)

    if colorby in ['Gene', 'Numerical']:
        cb = ax.figure.colorbar(sm, ax=ax, fraction=0.046, pad=0.04)
        cb.set_label(colorfield)
        cb.ax.set_title('p5–p95', fontsize='small', pad=4)
    elif colorby == 'Categorical':
        # Enrich legend labels with per-category cell counts
        counts = data[colorfield].value_counts()
        n_total = len(data)
        legend = ax.get_legend()
        if legend:
            for text in legend.get_texts():
                cat = text.get_text()
                if cat in counts:
                    pct = counts[cat] / n_total
                    text.set_text(f'{cat}  ({counts[cat]:,}\u2009|\u2009{pct:.0%})')
        sns.move_legend(ax, loc='upper left', bbox_to_anchor=(1, 1),
                        frameon=False, title=colorfield, fontsize=8)

    # Subtitle: dataset metadata
    n_cells = db.get('n_cells') or len(data)
    n_genes = db.get('n_genes')
    subtitle_parts = [f'n\u202f=\u202f{n_cells:,} cells']
    if n_genes:
        subtitle_parts.append(f'{n_genes:,} genes')
    subtitle = '  |  '.join(subtitle_parts)
    ax.set_title(f'{colorfield or emb_name}  —  {db["title"]}\n{subtitle}')


showplot(
    plotfunc,
    basename=f"{db['groupname']}_{db['title']}_umap",
    rawdata=data,
)
