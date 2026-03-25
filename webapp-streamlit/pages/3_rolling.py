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

    getcellkwargs = {}

    sorton = util.p_selectbox("Sort on", key='sortby', options=['Numerical', 'Gene'])
    if sorton == 'Gene':
        sortfield = gene_selector(client, db, key='gen2')
        getcellkwargs['genes'] = [sortfield]
    elif sorton == 'Numerical':
        sortfield = numerical_selector(client, db, key='num2')
        getcellkwargs['metadata'] = [sortfield]

    ploton = util.p_selectbox("Plot", key='ploton', options=['Numerical', 'Gene'])
    if ploton == 'Gene':
        plotfield = gene_selector(client, db)
        getcellkwargs['genes'] = getcellkwargs.get('genes', []) + [plotfield]
    elif ploton == 'Numerical':
        plotfield = numerical_selector(client, db)
        getcellkwargs['metadata'] = getcellkwargs.get('metadata', []) + [plotfield]

df = client.get_cells(db['id'], format='dataframe', **getcellkwargs)
df = df.set_index(df.columns[0])

with st.sidebar:
    windowsize = util.p_number_input(
        'Window size', key='ws',
        min_value=5, max_value=len(df) // 2,
        value=len(df) // 10)

# ── Plot tweaks ────────────────────────────────────────────────────────────────

_SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']

with st.expander("Plot Tweaks", expanded=False):
    c1, c2 = st.columns(2)
    with c1:
        rank_x = st.toggle('rank X', value=True)
        sn_style = util.p_selectbox('Figure style', options=_SNS_STYLES,
                                    key='snstyle', default_value='ticks')
    with c2:
        alpha = util.p_number_input('Alpha', key='a', value=0.9,
                                    max_value=1.0, min_value=0.0)
        font_scale = util.p_number_input('Font scale', key='fs', value=1.0,
                                         min_value=0.5, max_value=3.0)

# ── Title / subtitle ──────────────────────────────────────────────────────────

n_cells = len(df)
subtitle = f'n\u202f=\u202f{n_cells:,} cells  |  {db["title"]}  (window\u202f=\u202f{windowsize})'


def plot_fn(format='png'):
    return lib_plotting.plot_rolling(
        data_df=df.reset_index(),
        sort_field=sortfield,
        plot_field=plotfield,
        window_size=windowsize,
        rank_x=rank_x,
        alpha=alpha,
        font_scale=font_scale,
        style=sn_style,
        title=f'{plotfield} vs {sortfield}',
        subtitle=subtitle,
        format=format,
    )


# ── Figure caption ─────────────────────────────────────────────────────────────

legend = (
    f"Rolling mean of *{plotfield}* sorted by *{sortfield}* "
    f"(window = {windowsize} cells, {n_cells:,} total cells) "
    f"from \"{db['groupname']}\" — \"{db['title']}\". "
    f"Shaded band shows the 95% confidence interval of the rolling mean. "
    f"Overall *{plotfield}*: mean = {df[plotfield].mean():.3g}, "
    f"median = {df[plotfield].median():.3g}."
)

showplot(
    plot_fn,
    basename=f"{db['groupname']}_{db['title']}_rolling",
    rawdata=df,
    legend=legend,
)
