import matplotlib.pyplot as plt
import seaborn
import seaborn as sns
import streamlit as st
import util
from components import database_selector, gene_selector, showplot

import antclient

client = antclient.AnthiveClient()  # Auto-detects from environment or browser location

with st.sidebar:
    db = database_selector(client)
    gene = gene_selector(client, db)

    gd = client.get_cells(
        db['id'], genes=[gene], format='dataframe'
    )

    plot_type = util.p_selectbox('Plot', ['ecdf', 'kde', 'histogram'], key='plot')

legend = f"""
{plot_type.capitalize()} plot of *{gene}* gene expression (layer: "{db['layer']}") \
from "{db['groupname']}" — "{db['title']}" ({len(gd):,} cells). \
{(gd[gene] > 0).mean():.1%} of cells express this gene \
(mean = {gd[gene].mean():.3g}, median = {gd[gene].median():.3g}, \
std = {gd[gene].std():.3g}).
"""

_SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']


def plotfunc(ax, plot_type):
    with st.expander("Plot Tweaks", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            sn_style = util.p_selectbox(
                'Figure style', options=_SNS_STYLES,
                key='snstyle', default_value='ticks')
            plot_color = util.p_selectbox(
                'Color', options=['steelblue', 'coral', 'seagreen', 'mediumpurple', 'goldenrod'],
                key='pcolor', default_value='steelblue')
        with c2:
            font_scale = util.p_number_input(
                'Font scale', key='fs', value=1.0,
                min_value=0.5, max_value=3.0)

    sns.set_theme(style=sn_style, font_scale=font_scale * 0.9)

    if plot_type == 'ecdf':
        sns.ecdfplot(gd, x=gene, ax=ax, color=plot_color)
    elif plot_type == 'kde':
        sns.kdeplot(gd, x=gene, ax=ax, color=plot_color)
    elif plot_type == 'histogram':
        with st.sidebar:
            nobins = util.p_number_input(
                "Bins", key="bins",
                min_value=3, max_value=100, value=5)

        sns.histplot(gd, x=gene, ax=ax, bins=nobins, color=plot_color)

    n_cells = len(gd)
    nonzero_pct = (gd[gene] > 0).mean()
    ax.set_title(
        f'{gene}  ({plot_type})  —  {db["title"]}\n'
        f'n\u202f=\u202f{n_cells:,} cells  |  {nonzero_pct:.0%} expressing'
    )

stat_tab, = showplot(
    plotfunc,
    basename=f"{db['groupname']}_{db['title']}_gene_{gene}",
    rawdata=gd,
    legend=legend,
    xtabs=['Stats'],
    plot_type=plot_type)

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
