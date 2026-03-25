import matplotlib.pyplot as plt
import seaborn as sns
import streamlit as st
import util
from components import (categorical_selector, database_selector, gene_selector,
                        numerical_selector, showplot)

import antclient

client = antclient.AnthiveClient()

with st.sidebar:
    db = database_selector(client)
    cat_field = categorical_selector(client, db)

    y_type = util.p_selectbox(
        'Y axis', ['Count', 'Gene', 'Numerical'], key='ytype')

    y_field = None
    if y_type == 'Gene':
        y_field = gene_selector(client, db)
        plot_types = ['box', 'violin', 'bar']
    elif y_type == 'Numerical':
        y_field = numerical_selector(client, db)
        plot_types = ['box', 'violin', 'bar']
    else:
        plot_types = ['bar']

    plot_type = util.p_selectbox('Plot', plot_types, key='plot')


# Fetch data
if y_type == 'Gene':
    gd = client.get_cells(
        db['id'], genes=[y_field], metadata=[cat_field],
        layer=db['layer'], format='dataframe')
elif y_type == 'Numerical':
    gd = client.get_cells(
        db['id'], metadata=[cat_field, y_field],
        layer=db['layer'], format='dataframe')
else:
    gd = client.get_cells(
        db['id'], metadata=[cat_field],
        layer=db['layer'], format='dataframe')


cat_order = gd[cat_field].value_counts().index.tolist()


_SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']
_CAT_PALETTES = ['tab20', 'tab10', 'Set2', 'Set3', 'Paired', 'husl', 'hls']


def plotfunc(ax, plot_type, y_type, cat_field, y_field):
    with st.expander("Plot Tweaks", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            sn_style = util.p_selectbox(
                'Figure style', options=_SNS_STYLES,
                key='snstyle', default_value='ticks')
            palette = util.p_selectbox(
                'Palette', options=_CAT_PALETTES,
                key='pal', default_value='tab20')
        with c2:
            font_scale = util.p_number_input(
                'Font scale', key='fs', value=1.0,
                min_value=0.5, max_value=3.0)

    sns.set_theme(style=sn_style, font_scale=font_scale * 0.9)
    n_cats = len(cat_order)
    cat_colors = sns.color_palette(palette, n_colors=n_cats)

    if y_type == 'Count':
        counts = gd[cat_field].value_counts().reindex(cat_order)
        sns.barplot(x=counts.index, y=counts.values, ax=ax, palette=cat_colors)
        ax.set_xlabel(cat_field)
        ax.set_ylabel('Cell count')
        # Annotate bars with count + percentage
        total = counts.sum()
        for bar, cnt in zip(ax.patches, counts.values):
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                bar.get_height(),
                f'{int(cnt):,}\n({cnt/total:.0%})',
                ha='center', va='bottom', fontsize=7,
            )
    else:
        cat_counts = gd[cat_field].value_counts()
        x_labels = [f'{c}\n(n\u202f=\u202f{cat_counts.get(c, 0):,})' for c in cat_order]
        if plot_type == 'box':
            sns.boxplot(data=gd, x=cat_field, y=y_field,
                        order=cat_order, ax=ax, showfliers=False, palette=cat_colors)
        elif plot_type == 'violin':
            sns.violinplot(data=gd, x=cat_field, y=y_field,
                           order=cat_order, ax=ax, palette=cat_colors)
        elif plot_type == 'bar':
            sns.barplot(data=gd, x=cat_field, y=y_field,
                        order=cat_order, ax=ax, palette=cat_colors)
        ax.set_xticklabels(x_labels)

    plt.setp(ax.get_xticklabels(), rotation=45, ha='right')

    n_cells = len(gd)
    n_cells_str = db.get('n_cells') or n_cells
    subtitle = f'n\u202f=\u202f{n_cells_str:,} cells  |  {db["title"]}'
    if y_type == 'Count':
        ax.set_title(f'Cells per {cat_field}\n{subtitle}')
    else:
        ax.set_title(f'{y_field} by {cat_field}  ({plot_type})\n{subtitle}')


n_cells = len(gd)
n_cats = len(cat_order)
if y_type == 'Count':
    legend = (
        f"Cell counts per *{cat_field}* category ({n_cats} categories, {n_cells:,} total cells) "
        f"from \"{db['groupname']}\" — \"{db['title']}\". "
        f"Largest category: {cat_order[0]} ({gd[cat_field].value_counts().iloc[0]:,} cells, "
        f"{gd[cat_field].value_counts().iloc[0]/n_cells:.1%})."
    )
    basename_suffix = "count"
else:
    vals = gd[y_field].dropna()
    legend = (
        f"{plot_type.capitalize()} plot of *{y_field}* ({y_type.lower()}) "
        f"by *{cat_field}* ({n_cats} categories, {n_cells:,} cells) "
        f"from \"{db['groupname']}\" — \"{db['title']}\". "
        f"Overall: mean = {vals.mean():.3g}, median = {vals.median():.3g}, "
        f"std = {vals.std():.3g}."
    )
    basename_suffix = y_field


stats_tab, = showplot(
    plotfunc,
    basename=f"{db['groupname']}_{db['title']}_cat_{cat_field}_{basename_suffix}",
    rawdata=gd,
    legend=legend,
    xtabs=['Stats'],
    plot_type=plot_type,
    y_type=y_type,
    cat_field=cat_field,
    y_field=y_field,
)

with stats_tab:
    if y_type == 'Count':
        counts = gd[cat_field].value_counts().rename('count')
        stats_df = counts.reset_index()
        stats_df.columns = [cat_field, 'count']
        stats_df['percent'] = (100 * stats_df['count'] / stats_df['count'].sum()).round(2)
        st.dataframe(stats_df)
    else:
        stats_df = (gd.groupby(cat_field)[y_field]
                    .agg(count='count', mean='mean', std='std', median='median')
                    .round(4))
        st.dataframe(stats_df)
