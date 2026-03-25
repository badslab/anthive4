import numpy as np
import streamlit as st
import util
import plotting as lib_plotting  # lib/ added to sys.path by components.py
from components import (categorical_selector, database_selector, gene_selector,
                        numerical_selector, showplot)

import antclient

client = antclient.AnthiveClient()

with st.sidebar:
    databases = client.get_databases()
    db2 = [x for x in databases
           if x.get('embeddings') and len(x.get('embeddings', {})) > 0]
    db = database_selector(client, databases=db2)

    embeddings = client.get_embeddings(db['id'])
    emname = {key: info['name'] for key, info in embeddings.items()}
    emb_name = util.p_selectbox(
        'Embedding', options=list(embeddings.keys()), key='emb',
        default_value='X_umap', format_func=lambda x: emname.get(x, x))

data = client.get_embedding_data(db['id'], emb_name, format='dataframe')
data = data.set_index(data.columns[0])
ekey0 = data.columns[-2]
ekey1 = data.columns[-1]

with st.sidebar:
    colorby = util.p_selectbox(
        "Color by", key='colby',
        options=['Gene', 'Numerical', 'Categorical'])

colorfield: str = ""
if colorby == 'Gene':
    with st.sidebar:
        colorfield = gene_selector(client, db)
    gd = client.get_cells(db['id'], genes=[colorfield], format='dataframe')
elif colorby == 'Categorical':
    with st.sidebar:
        colorfield = categorical_selector(client, db)
    gd = client.get_cells(db['id'], metadata=[colorfield], format='dataframe')
elif colorby == 'Numerical':
    with st.sidebar:
        colorfield = numerical_selector(client, db)
    gd = client.get_cells(db['id'], metadata=[colorfield], format='dataframe')
else:
    st.stop()

gd = gd.set_index(gd.columns[0])
data[colorfield] = gd

# ── Plot tweaks ────────────────────────────────────────────────────────────────

_CONT_CMAPS = ['cividis', 'viridis', 'plasma', 'magma', 'inferno',
               'mako', 'rocket', 'Blues', 'Reds', 'YlOrRd', 'RdBu_r']
_SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']

with st.expander("Plot Tweaks", expanded=False):
    c1, c2 = st.columns(2)
    with c1:
        point_size = util.p_number_input('Point size', value=3, min_value=1,
                                         max_value=100, key='ps')
        sn_style = util.p_selectbox('Figure style', options=_SNS_STYLES,
                                    key='snstyle', default_value='ticks')
    with c2:
        alpha = util.p_number_input('Alpha', key='a', value=0.9,
                                    max_value=1.0, min_value=0.0)
        font_scale = util.p_number_input('Font scale', key='fs', value=1.0,
                                         min_value=0.5, max_value=3.0)
    if colorby in ['Gene', 'Numerical']:
        cont_cmap = util.p_selectbox('Colormap', options=_CONT_CMAPS,
                                     key='cmap', default_value='cividis')
    else:
        cont_cmap = 'cividis'

# ── Prepare data for lib/plotting ─────────────────────────────────────────────

# embedding_df: [cell_name, ekey0, ekey1]  (color field excluded)
emb_df = data[[ekey0, ekey1]].reset_index()
emb_df = emb_df.rename(columns={emb_df.columns[0]: 'cell_name'})

# color_df: [cell_name, colorfield]
color_df_lib = data[[colorfield]].reset_index()
color_df_lib = color_df_lib.rename(columns={color_df_lib.columns[0]: 'cell_name'})

color_type = {'Gene': 'gene', 'Numerical': 'numerical', 'Categorical': 'categorical'}[colorby]

n_cells = db.get('n_cells') or len(data)
n_genes = db.get('n_genes')
subtitle_parts = [f'n\u202f=\u202f{n_cells:,} cells']
if n_genes:
    subtitle_parts.append(f'{n_genes:,} genes')
subtitle = '  |  '.join(subtitle_parts)
plot_title = f'{colorfield or emb_name}  —  {db["title"]}'


def plot_fn(format='png'):
    return lib_plotting.plot_umap(
        embedding_df=emb_df,
        color_df=color_df_lib,
        color_field=colorfield,
        color_type=color_type,
        point_size=point_size,
        alpha=alpha,
        font_scale=font_scale,
        style=sn_style,
        colormap=cont_cmap,
        title=plot_title,
        subtitle=subtitle,
        format=format,
    )


# ── Figure caption ─────────────────────────────────────────────────────────────

_ds = (f'"{db["groupname"]}" — "{db["title"]}" ({n_cells:,} cells'
       + (f', {n_genes:,} genes' if n_genes else '') + ')')

if colorby == 'Gene':
    _vals = data[colorfield].dropna()
    umap_legend = (
        f"UMAP embedding of {_ds} colored by expression of *{colorfield}* "
        f"(layer: {db['layer']}). "
        f"{(_vals > 0).mean():.1%} of cells express this gene. "
        f"Mean = {_vals.mean():.3g}, median = {_vals.median():.3g}. "
        f"Color scale (cividis) spans the 5th–95th percentile range."
    )
elif colorby == 'Numerical':
    _vals = data[colorfield].dropna()
    umap_legend = (
        f"UMAP embedding of {_ds} colored by *{colorfield}* (numerical metadata). "
        f"Mean = {_vals.mean():.3g}, median = {_vals.median():.3g}, "
        f"std = {_vals.std():.3g}. "
        f"Color scale (cividis) spans the 5th–95th percentile range."
    )
else:
    _n_cats = data[colorfield].nunique()
    umap_legend = (
        f"UMAP embedding of {_ds} colored by *{colorfield}* ({_n_cats} categories). "
        f"Each dot represents one cell; colors denote distinct {colorfield} categories."
    )

showplot(
    plot_fn,
    basename=f"{db['groupname']}_{db['title']}_umap",
    rawdata=data,
    legend=umap_legend,
)
