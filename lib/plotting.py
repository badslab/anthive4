"""
Plotting functions for Anthive — all return PNG or SVG bytes.

Each function accepts pandas DataFrames and renders with matplotlib/seaborn.
Common parameters width, height, dpi, format, font_scale, and style control
output size, resolution, and appearance.

format='png' (default) or format='svg' — passed straight to fig.savefig().
"""

import io
from typing import Optional

import matplotlib
matplotlib.use('Agg')  # non-interactive backend — must precede pyplot import
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import numpy as np
from matplotlib.figure import Figure as MplFigure
from scipy import stats as scipy_stats
import seaborn as sns
import pandas as pd


_DEFAULT_PALETTE = 'tab20'
_DEFAULT_COLORMAP = 'cividis'
_DEFAULT_STYLE = 'ticks'


def _setup_style(style: str = _DEFAULT_STYLE, font_scale: float = 1.0) -> None:
    sns.set_theme(style=style, font_scale=font_scale * 0.9)


def _render(fig: MplFigure, dpi: int, format: str = 'png') -> bytes:
    """Render figure to bytes (PNG or SVG) and close it."""
    buf = io.BytesIO()
    fig.savefig(buf, format=format, dpi=dpi, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def _set_title(ax, main_title: str, subtitle: Optional[str], n_cells: int) -> None:
    """Build a two-line title.

    When subtitle is explicitly supplied, use it verbatim (the caller already
    put n_cells in there).  When it is absent, append the cell count inline.
    """
    cell_str = f'n\u202f=\u202f{n_cells:,}'
    if subtitle:
        ax.set_title(f'{main_title}\n{subtitle}')
    else:
        ax.set_title(f'{main_title}  ({cell_str})')


# ── UMAP ──────────────────────────────────────────────────────────────────────

def plot_umap(
    embedding_df: pd.DataFrame,
    color_df: Optional[pd.DataFrame],
    color_field: Optional[str],
    color_type: str = 'categorical',
    width: float = 8,
    height: float = 6,
    dpi: int = 150,
    point_size: float = 3,
    alpha: float = 0.8,
    palette: str = _DEFAULT_PALETTE,
    colormap: str = _DEFAULT_COLORMAP,
    font_scale: float = 1.0,
    style: str = _DEFAULT_STYLE,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    format: str = 'png',
) -> bytes:
    """UMAP scatter plot, optionally colored by gene / category / numerical.

    Args:
        embedding_df: DataFrame with columns [cell_name, dim_0, dim_1].
                      'cell_name' may be the index or a regular column.
        color_df:     DataFrame with [cell_name, <color_field>], or None when
                      color_field is already a column in embedding_df.
        color_field:  Name of the column to use for colouring.
        color_type:   'categorical', 'numerical', or 'gene'.
        width, height: Figure size in inches.
        dpi:          Output resolution (ignored for SVG).
        point_size:   Scatter point size (s=).
        alpha:        Point transparency (0–1).
        palette:      Seaborn/matplotlib palette name for categorical data.
        colormap:     Matplotlib colormap name for continuous (numerical/gene) data.
        font_scale:   Relative font scale (1.0 = default).
        style:        Seaborn figure style.
        title:        Override plot title (default: color_field name).
        subtitle:     Second title line shown verbatim (n_cells not added when set).
        format:       'png' (default) or 'svg'.
    """
    _setup_style(style=style, font_scale=font_scale)
    fig, ax = plt.subplots(figsize=(width, height))

    # Normalise: ensure cell_name is a column (not just the index)
    plot_df = embedding_df.copy()
    if 'cell_name' not in plot_df.columns:
        plot_df = plot_df.reset_index()
        plot_df = plot_df.rename(columns={plot_df.columns[0]: 'cell_name'})

    # The embedding coords are always the last two columns after cell_name
    x_col = plot_df.columns[-2]
    y_col = plot_df.columns[-1]
    n_cells = len(plot_df)

    # Merge colour data
    if color_df is not None and color_field:
        color_values = color_df.set_index('cell_name')[color_field]
        plot_df[color_field] = color_values.reindex(plot_df['cell_name'].values).values
    # else: color_field (if set) is assumed to already be in plot_df

    if color_field and color_field in plot_df.columns:
        if color_type in ('numerical', 'gene'):
            vals = plot_df[color_field].values.astype(float)
            p5   = float(np.nanquantile(vals, 0.05))
            p50  = float(np.nanquantile(vals, 0.50))
            p95  = float(np.nanquantile(vals, 0.95))
            mean_val = float(np.nanmean(vals))
            norm = mcolors.Normalize(vmin=p5, vmax=p95)
            sc = ax.scatter(
                plot_df[x_col].values, plot_df[y_col].values,
                c=vals, cmap=colormap, norm=norm,
                s=point_size, alpha=alpha, linewidths=0,
            )
            cb = fig.colorbar(sc, ax=ax, fraction=0.046, pad=0.04)
            fmt = '.3g'
            cb.set_label(
                f'{color_field}\n'
                f'p5 = {p5:{fmt}}   median = {p50:{fmt}}   p95 = {p95:{fmt}}\n'
                f'mean = {mean_val:{fmt}}',
                fontsize=9, labelpad=8,
            )
        else:  # categorical
            sns.scatterplot(
                data=plot_df, x=x_col, y=y_col,
                hue=color_field, palette=palette,
                linewidth=0, s=point_size, alpha=alpha, ax=ax,
            )
            _enrich_categorical_legend(ax, plot_df, color_field)
    else:
        sns.scatterplot(
            data=plot_df, x=x_col, y=y_col,
            linewidth=0, s=point_size, alpha=alpha, color='steelblue', ax=ax,
        )

    ax.set_xlabel(str(x_col).replace('dim_', 'UMAP '))
    ax.set_ylabel(str(y_col).replace('dim_', 'UMAP '))
    _set_title(ax, title or (color_field or 'UMAP'), subtitle, n_cells)
    sns.despine(ax=ax)

    return _render(fig, dpi, format)


def _enrich_categorical_legend(
    ax: plt.Axes,
    plot_df: pd.DataFrame,
    color_field: str,
) -> None:
    """Replace plain category labels with 'label  (count | pct)' form."""
    counts = plot_df[color_field].value_counts()
    n_total = len(plot_df)
    n_cats = int(plot_df[color_field].nunique())

    legend = ax.get_legend()
    if legend is None:
        return

    for text in legend.get_texts():
        cat = text.get_text()
        if cat in counts:
            pct = counts[cat] / n_total
            text.set_text(f'{cat}  ({counts[cat]:,}\u2009|\u2009{pct:.1%})')

    font_sz = max(7, min(10, 120 // max(n_cats, 1)))
    if n_cats > 12:
        ax.legend(
            bbox_to_anchor=(1.02, 1), loc='upper left',
            fontsize=font_sz, markerscale=2,
            title=color_field, title_fontsize=10, frameon=False,
        )
    else:
        ax.legend(fontsize=font_sz, markerscale=2,
                  title=color_field, title_fontsize=10, frameon=False)


# ── Gene expression distribution ──────────────────────────────────────────────

def plot_gene(
    data_df: pd.DataFrame,
    gene_field: str,
    plot_type: str = 'ecdf',
    bins: int = 20,
    width: float = 7,
    height: float = 4,
    dpi: int = 150,
    color: str = 'steelblue',
    font_scale: float = 1.0,
    style: str = _DEFAULT_STYLE,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    format: str = 'png',
) -> bytes:
    """Expression distribution for one gene: ecdf, kde, or histogram.

    Args:
        data_df:    DataFrame with at least [cell_name, <gene_field>].
        gene_field: Gene (column) name.
        plot_type:  'ecdf' | 'kde' | 'histogram'.
        bins:       Number of histogram bins (ignored for ecdf/kde).
        width, height: Figure size in inches.
        dpi:        Output resolution (ignored for SVG).
        color:      Line/bar fill colour.
        font_scale: Relative font scale (1.0 = default).
        style:      Seaborn figure style.
        title:      Override plot title.
        subtitle:   Second title line shown verbatim.
        format:     'png' (default) or 'svg'.
    """
    _setup_style(style=style, font_scale=font_scale)
    fig, ax = plt.subplots(figsize=(width, height))
    n_cells = len(data_df)

    if plot_type == 'ecdf':
        sns.ecdfplot(data=data_df, x=gene_field, ax=ax, color=color)
    elif plot_type == 'kde':
        sns.kdeplot(data=data_df, x=gene_field, ax=ax, color=color)
    else:  # histogram
        sns.histplot(data=data_df, x=gene_field, bins=bins, ax=ax, color=color)

    ax.set_xlabel(gene_field)
    _set_title(ax, title or f'{gene_field} ({plot_type})', subtitle, n_cells)
    sns.despine(ax=ax)

    return _render(fig, dpi, format)


# ── Categorical breakdown ──────────────────────────────────────────────────────

def plot_cat(
    data_df: pd.DataFrame,
    cat_field: str,
    y_field: Optional[str] = None,
    y_type: str = 'count',
    plot_type: str = 'bar',
    width: float = 8,
    height: float = 5,
    dpi: int = 150,
    palette: str = _DEFAULT_PALETTE,
    font_scale: float = 1.0,
    style: str = _DEFAULT_STYLE,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    format: str = 'png',
) -> bytes:
    """Values grouped by a categorical field.

    Args:
        data_df:    DataFrame with [cell_name, cat_field, (y_field)].
        cat_field:  Categorical column to group by.
        y_field:    Gene or numerical column for Y axis (None → cell counts).
        y_type:     'count' | 'gene' | 'numerical'.
        plot_type:  'bar' | 'box' | 'violin'.
        width, height: Figure size in inches.
        dpi:        Output resolution (ignored for SVG).
        palette:    Colour palette for category bars.
        font_scale: Relative font scale (1.0 = default).
        style:      Seaborn figure style.
        title:      Override plot title.
        subtitle:   Second title line shown verbatim.
        format:     'png' (default) or 'svg'.
    """
    _setup_style(style=style, font_scale=font_scale)
    fig, ax = plt.subplots(figsize=(width, height))
    n_cells = len(data_df)

    cat_order = data_df[cat_field].value_counts().index.tolist()
    n_cats = len(cat_order)
    cat_colors = sns.color_palette(palette, n_colors=n_cats)

    if y_type == 'count':
        counts = data_df[cat_field].value_counts().reindex(cat_order)
        sns.barplot(x=counts.index, y=counts.values, ax=ax, palette=cat_colors)
        ax.set_ylabel('Cell count')
        total = counts.sum()
        for bar, cnt in zip(ax.patches, counts.values):
            ax.text(
                bar.get_x() + bar.get_width() / 2,
                bar.get_height(),
                f'{int(cnt):,}\n({cnt/total:.0%})',
                ha='center', va='bottom', fontsize=7,
            )
        auto_title = f'Cells per {cat_field}'
    elif plot_type == 'box':
        x_labels = _group_labels(data_df, cat_field, cat_order)
        sns.boxplot(data=data_df, x=cat_field, y=y_field,
                    order=cat_order, ax=ax, showfliers=False, palette=cat_colors)
        ax.set_xticklabels(x_labels)
        auto_title = f'{y_field} by {cat_field} (box)'
    elif plot_type == 'violin':
        x_labels = _group_labels(data_df, cat_field, cat_order)
        sns.violinplot(data=data_df, x=cat_field, y=y_field,
                       order=cat_order, ax=ax, palette=cat_colors)
        ax.set_xticklabels(x_labels)
        auto_title = f'{y_field} by {cat_field} (violin)'
    else:  # bar
        x_labels = _group_labels(data_df, cat_field, cat_order)
        sns.barplot(data=data_df, x=cat_field, y=y_field,
                    order=cat_order, ax=ax, palette=cat_colors)
        ax.set_xticklabels(x_labels)
        auto_title = f'{y_field} by {cat_field}'

    ax.set_xlabel(cat_field)
    plt.setp(ax.get_xticklabels(), rotation=45, ha='right')
    _set_title(ax, title or auto_title, subtitle, n_cells)
    sns.despine(ax=ax)
    fig.tight_layout()

    return _render(fig, dpi, format)


# ── Numerical field distribution ───────────────────────────────────────────────

def plot_num(
    data_df: pd.DataFrame,
    num_field: str,
    cat_field: Optional[str] = None,
    plot_type: str = 'ecdf',
    bins: int = 20,
    width: float = 7,
    height: float = 4,
    dpi: int = 150,
    color: str = 'steelblue',
    palette: str = _DEFAULT_PALETTE,
    font_scale: float = 1.0,
    style: str = _DEFAULT_STYLE,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    format: str = 'png',
) -> bytes:
    """Numerical metadata field distribution, optionally grouped by category.

    Without cat_field: ecdf, kde, or histogram.
    With cat_field:    box, violin, or bar grouped by category.

    Args:
        data_df:    DataFrame with [cell_name, num_field, (cat_field)].
        num_field:  Numerical column name.
        cat_field:  Optional groupby categorical column.
        plot_type:  'ecdf' | 'kde' | 'histogram' | 'box' | 'violin' | 'bar'.
        bins:       Histogram bins (default 20).
        width, height: Figure size in inches.
        dpi:        Output resolution (ignored for SVG).
        color:      Line/bar colour for ungrouped plots.
        palette:    Colour palette for grouped (categorical) plots.
        font_scale: Relative font scale (1.0 = default).
        style:      Seaborn figure style.
        title:      Override plot title.
        subtitle:   Second title line shown verbatim.
        format:     'png' (default) or 'svg'.
    """
    _setup_style(style=style, font_scale=font_scale)
    fig, ax = plt.subplots(figsize=(width, height))
    n_cells = len(data_df)

    if cat_field:
        cat_order = data_df[cat_field].value_counts().index.tolist()
        n_cats = len(cat_order)
        cat_colors = sns.color_palette(palette, n_colors=n_cats)
        x_labels = _group_labels(data_df, cat_field, cat_order)
        if plot_type == 'box':
            sns.boxplot(data=data_df, x=cat_field, y=num_field,
                        order=cat_order, ax=ax, showfliers=False, palette=cat_colors)
        elif plot_type == 'violin':
            sns.violinplot(data=data_df, x=cat_field, y=num_field,
                           order=cat_order, ax=ax, palette=cat_colors)
        else:  # bar
            sns.barplot(data=data_df, x=cat_field, y=num_field,
                        order=cat_order, ax=ax, palette=cat_colors)
        ax.set_xticklabels(x_labels)
        ax.set_xlabel(cat_field)
        plt.setp(ax.get_xticklabels(), rotation=45, ha='right')
        auto_title = f'{num_field} by {cat_field}'
    else:
        if plot_type == 'ecdf':
            sns.ecdfplot(data=data_df, x=num_field, ax=ax, color=color)
        elif plot_type == 'kde':
            sns.kdeplot(data=data_df, x=num_field, ax=ax, color=color)
        else:  # histogram
            sns.histplot(data=data_df, x=num_field, bins=bins, ax=ax, color=color)
        ax.set_xlabel(num_field)
        auto_title = f'{num_field} ({plot_type})'

    _set_title(ax, title or auto_title, subtitle, n_cells)
    sns.despine(ax=ax)
    if cat_field:
        fig.tight_layout()

    return _render(fig, dpi, format)


# ── Rolling mean ───────────────────────────────────────────────────────────────

def plot_rolling(
    data_df: pd.DataFrame,
    sort_field: str,
    plot_field: str,
    window_size: int = 100,
    rank_x: bool = True,
    alpha: float = 0.8,
    width: float = 9,
    height: float = 5,
    dpi: int = 150,
    font_scale: float = 1.0,
    style: str = _DEFAULT_STYLE,
    title: Optional[str] = None,
    subtitle: Optional[str] = None,
    format: str = 'png',
) -> bytes:
    """Rolling mean of plot_field sorted by sort_field, with 95% CI band.

    Args:
        data_df:     DataFrame containing both sort_field and plot_field.
                     Will be sorted by sort_field internally.
        sort_field:  Column used for sorting the X axis.
        plot_field:  Column whose rolling mean is plotted on Y.
        window_size: Rolling window in number of cells (default 100).
        rank_x:      If True, use rank (0…n-1) for the X axis instead of the
                     raw sort_field values.
        alpha:       Line/CI transparency (default 0.8).
        width, height: Figure size in inches.
        dpi:         Output resolution (ignored for SVG).
        font_scale:  Relative font scale (1.0 = default).
        style:       Seaborn figure style.
        title:       Override plot title.
        subtitle:    Second title line shown verbatim.
        format:      'png' (default) or 'svg'.
    """
    _setup_style(style=style, font_scale=font_scale)
    fig, ax = plt.subplots(figsize=(width, height))

    df = data_df.sort_values(by=sort_field).copy()
    n_cells = len(df)
    df['__x'] = range(n_cells)

    roll = df[plot_field].rolling(window_size, center=True, min_periods=4)
    df['__roll_mean'] = roll.mean()
    df['__roll_std']  = roll.std()
    df['__roll_n']    = roll.count()
    df['__roll_ci95'] = df.apply(
        lambda r: scipy_stats.t.ppf(0.975, r['__roll_n'] - 1)
                  * r['__roll_std'] / np.sqrt(r['__roll_n'])
        if r['__roll_n'] > 1 else np.nan,
        axis=1,
    )

    xcol = '__x' if rank_x else sort_field
    ax.fill_between(
        df[xcol],
        df['__roll_mean'] - df['__roll_ci95'],
        df['__roll_mean'] + df['__roll_ci95'],
        alpha=0.3, label='95% CI',
    )
    ax.plot(df[xcol], df['__roll_mean'], alpha=alpha,
            label=f'{plot_field} (rolling mean)')
    ax.set_xlabel('rank' if rank_x else sort_field)
    ax.set_ylabel(plot_field)
    ax.legend(fontsize=9)

    auto_title = f'{plot_field} vs {sort_field}  (window\u202f=\u202f{window_size})'
    _set_title(ax, title or auto_title, subtitle, n_cells)
    sns.despine(ax=ax)

    return _render(fig, dpi, format)


# ── helpers ────────────────────────────────────────────────────────────────────

def _group_labels(
    data_df: pd.DataFrame,
    cat_field: str,
    cat_order: list,
) -> list:
    """Build x-tick labels of the form 'CellType\\n(n=1,234)' for grouped plots."""
    counts = data_df[cat_field].value_counts()
    return [f'{cat}\n(n\u202f=\u202f{counts.get(cat, 0):,})' for cat in cat_order]
