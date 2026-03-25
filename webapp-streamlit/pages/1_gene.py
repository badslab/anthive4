import streamlit as st
import util
import plotting as lib_plotting  # lib/ added to sys.path by components.py
from components import database_selector, gene_selector, showplot

import antclient

client = antclient.AnthiveClient()

with st.sidebar:
    db = database_selector(client)
    gene = gene_selector(client, db)
    gd = client.get_cells(db['id'], genes=[gene], format='dataframe')
    plot_type = util.p_selectbox('Plot', ['ecdf', 'kde', 'histogram'], key='plot')

# ── Plot tweaks ────────────────────────────────────────────────────────────────

_SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']

with st.expander("Plot Tweaks", expanded=False):
    c1, c2 = st.columns(2)
    with c1:
        sn_style = util.p_selectbox('Figure style', options=_SNS_STYLES,
                                    key='snstyle', default_value='ticks')
        plot_color = util.p_selectbox(
            'Color', options=['steelblue', 'coral', 'seagreen',
                              'mediumpurple', 'goldenrod'],
            key='pcolor', default_value='steelblue')
    with c2:
        font_scale = util.p_number_input('Font scale', key='fs', value=1.0,
                                         min_value=0.5, max_value=3.0)
        if plot_type == 'histogram':
            nobins = util.p_number_input('Bins', key='bins',
                                         min_value=3, max_value=100, value=5)
        else:
            nobins = 20

# ── Title / subtitle ──────────────────────────────────────────────────────────

n_cells = len(gd)
nonzero_pct = (gd[gene] > 0).mean()
plot_title = f'{gene}  ({plot_type})  —  {db["title"]}'
subtitle = f'n\u202f=\u202f{n_cells:,} cells  |  {nonzero_pct:.0%} expressing'


def plot_fn(format='png'):
    return lib_plotting.plot_gene(
        data_df=gd,
        gene_field=gene,
        plot_type=plot_type,
        bins=nobins,
        color=plot_color,
        font_scale=font_scale,
        style=sn_style,
        title=plot_title,
        subtitle=subtitle,
        format=format,
    )


# ── Figure caption ─────────────────────────────────────────────────────────────

legend = (
    f"{plot_type.capitalize()} plot of *{gene}* gene expression "
    f"(layer: \"{db['layer']}\") "
    f"from \"{db['groupname']}\" — \"{db['title']}\" ({n_cells:,} cells). "
    f"{nonzero_pct:.1%} of cells express this gene "
    f"(mean = {gd[gene].mean():.3g}, median = {gd[gene].median():.3g}, "
    f"std = {gd[gene].std():.3g})."
)

stat_tab, = showplot(
    plot_fn,
    basename=f"{db['groupname']}_{db['title']}_gene_{gene}",
    rawdata=gd,
    legend=legend,
    xtabs=['Stats'])

with stat_tab:
    import pandas as pd
    nonzero = gd[gd[gene] > 0]
    stats = pd.Series({
        "Gene": gene,
        "No entries": f"{len(gd):,d}",
        "No non zero": f"{len(nonzero):,d}",
        "% non zero": f"{100 * nonzero.shape[0] / gd.shape[0]:.2f}%",
        "Mean": f"{gd[gene].mean():.3g}",
        "Std": f"{gd[gene].std():.3g}",
        "Median": f"{gd[gene].median():.3g}",
        "Min": f"{gd[gene].min():.3g}",
        "10% quantile": f"{gd[gene].quantile(0.1):.3g}",
        "90% quantile": f"{gd[gene].quantile(0.9):.3g}",
        "Max": f"{gd[gene].max():.3g}",
    })
    stats.name = 'value'
    st.write(stats)
