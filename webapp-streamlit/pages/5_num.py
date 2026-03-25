import matplotlib.pyplot as plt
import seaborn as sns
import streamlit as st
import util
from components import (categorical_selector, database_selector,
                        numerical_selector, showplot)

import antclient

client = antclient.AnthiveClient()

with st.sidebar:
    db = database_selector(client)
    num_field = numerical_selector(client, db)

    group_by = util.p_selectbox(
        'Group by', ['None', 'Categorical'], key='grp')

    cat_field = None
    if group_by == 'Categorical':
        cat_field = categorical_selector(client, db)
        plot_types = ['box', 'violin', 'bar']
    else:
        plot_types = ['ecdf', 'kde', 'histogram']

    plot_type = util.p_selectbox('Plot', plot_types, key='plot')


# Fetch data
if cat_field:
    gd = client.get_cells(
        db['id'], metadata=[num_field, cat_field],
        format='dataframe')
else:
    gd = client.get_cells(
        db['id'], metadata=[num_field],
        format='dataframe')


_SNS_STYLES = ['ticks', 'whitegrid', 'darkgrid', 'white', 'dark']
_CAT_PALETTES = ['tab20', 'tab10', 'Set2', 'Set3', 'Paired', 'husl', 'hls']


def plotfunc(ax, plot_type, num_field, cat_field):
    with st.expander("Plot Tweaks", expanded=False):
        c1, c2 = st.columns(2)
        with c1:
            sn_style = util.p_selectbox(
                'Figure style', options=_SNS_STYLES,
                key='snstyle', default_value='ticks')
            if cat_field:
                palette = util.p_selectbox(
                    'Palette', options=_CAT_PALETTES,
                    key='pal', default_value='tab20')
            else:
                plot_color = util.p_selectbox(
                    'Color', options=['steelblue', 'coral', 'seagreen', 'mediumpurple', 'goldenrod'],
                    key='pcolor', default_value='steelblue')
        with c2:
            font_scale = util.p_number_input(
                'Font scale', key='fs', value=1.0,
                min_value=0.5, max_value=3.0)

    sns.set_theme(style=sn_style, font_scale=font_scale * 0.9)

    if cat_field:
        cat_order = gd[cat_field].value_counts().index.tolist()
        n_cats = len(cat_order)
        cat_colors = sns.color_palette(palette, n_colors=n_cats)
        cat_counts = gd[cat_field].value_counts()
        x_labels = [f'{c}\n(n\u202f=\u202f{cat_counts.get(c, 0):,})' for c in cat_order]
        if plot_type == 'box':
            sns.boxplot(data=gd, x=cat_field, y=num_field,
                        order=cat_order, ax=ax, showfliers=False, palette=cat_colors)
        elif plot_type == 'violin':
            sns.violinplot(data=gd, x=cat_field, y=num_field,
                           order=cat_order, ax=ax, palette=cat_colors)
        elif plot_type == 'bar':
            sns.barplot(data=gd, x=cat_field, y=num_field,
                        order=cat_order, ax=ax, palette=cat_colors)
        ax.set_xticklabels(x_labels)
        plt.setp(ax.get_xticklabels(), rotation=45, ha='right')
    elif plot_type == 'ecdf':
        sns.ecdfplot(gd, x=num_field, ax=ax, color=plot_color)
    elif plot_type == 'kde':
        sns.kdeplot(gd, x=num_field, ax=ax, color=plot_color)
    elif plot_type == 'histogram':
        with st.sidebar:
            nobins = util.p_number_input(
                "Bins", key="bins",
                min_value=3, max_value=100, value=20)
        sns.histplot(gd, x=num_field, ax=ax, bins=nobins, color=plot_color)

    n_cells = len(gd)
    n_cells_str = db.get('n_cells') or n_cells
    if cat_field:
        subtitle = f'n\u202f=\u202f{n_cells_str:,} cells  |  {db["title"]}'
        ax.set_title(f'{num_field} by {cat_field}  ({plot_type})\n{subtitle}')
    else:
        subtitle = f'n\u202f=\u202f{n_cells_str:,} cells  |  {db["title"]}'
        ax.set_title(f'{num_field}  ({plot_type})\n{subtitle}')


vals = gd[num_field].dropna()
n_cells = len(gd)
if cat_field:
    n_cats = gd[cat_field].nunique()
    legend = (
        f"{plot_type.capitalize()} plot of *{num_field}* (numerical) "
        f"by *{cat_field}* ({n_cats} categories, {n_cells:,} cells) "
        f"from \"{db['groupname']}\" — \"{db['title']}\". "
        f"Overall: mean = {vals.mean():.3g}, median = {vals.median():.3g}, "
        f"std = {vals.std():.3g}."
    )
    basename_suffix = f"{num_field}_by_{cat_field}"
else:
    legend = (
        f"{plot_type.capitalize()} plot of *{num_field}* (numerical, {n_cells:,} cells) "
        f"from \"{db['groupname']}\" — \"{db['title']}\". "
        f"Mean = {vals.mean():.3g}, median = {vals.median():.3g}, "
        f"std = {vals.std():.3g}, range = [{vals.min():.3g}, {vals.max():.3g}]."
    )
    basename_suffix = num_field


stats_tab, = showplot(
    plotfunc,
    basename=f"{db['groupname']}_{db['title']}_num_{basename_suffix}",
    rawdata=gd,
    legend=legend,
    xtabs=['Stats'],
    plot_type=plot_type,
    num_field=num_field,
    cat_field=cat_field,
)

with stats_tab:
    import pandas as pd
    if cat_field:
        stats_df = (gd.groupby(cat_field)[num_field]
                    .agg(count='count', mean='mean', std='std', median='median')
                    .round(4))
        st.dataframe(stats_df)
    else:
        stats = pd.Series({
            "Field": num_field,
            "Count": f"{len(gd):,d}",
            "Mean": f"{gd[num_field].mean():.3g}",
            "Std": f"{gd[num_field].std():.3g}",
            "Median": f"{gd[num_field].median():.3g}",
            "Min": f"{gd[num_field].min():.3g}",
            "10% quantile": f"{gd[num_field].quantile(0.1):.3g}",
            "90% quantile": f"{gd[num_field].quantile(0.9):.3g}",
            "Max": f"{gd[num_field].max():.3g}",
        })
        stats.name = 'value'
        st.write(stats)
