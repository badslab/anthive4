"""
Plotting functions for Anthive — all return PNG bytes.

Each function accepts pandas DataFrames and renders with matplotlib/seaborn,
mirroring the Streamlit visualisation pages. Common parameters width, height,
and dpi control output size and resolution.
"""

import io
from typing import Optional

import matplotlib
matplotlib.use('Agg')  # non-interactive backend — must precede pyplot import
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import numpy as np
from matplotlib.figure import Figure as MplFigure
import seaborn as sns
import pandas as pd


_DEFAULT_PALETTE = 'tab20'
_DEFAULT_COLORMAP = 'cividis'
_DEFAULT_STYLE = 'ticks'


def _setup_style(style: str = _DEFAULT_STYLE, font_scale: float = 1.0) -> None:
    sns.set_theme(style=style, font_scale=font_scale * 0.9)


def _render_png(fig: MplFigure, dpi: int) -> bytes:
    """Render figure to PNG bytes and close it immediately."""
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=dpi, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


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
) -> bytes:
    """UMAP scatter plot, optionally colored by gene / category / numerical.

    Args:
        embedding_df: DataFrame with columns [cell_name, dim_0, dim_1].
        color_df:     DataFrame with [cell_name, <color_field>] or None.
        color_field:  Name of the column to use for colouring.
        color_type:   'categorical', 'numerical', or 'gene'.
        width, height: Figure size in inches.
        dpi:          Output resolution.
        point_size:   Scatter point size (s=).
        alpha:        Point transparency (0–1).
        palette:      Seaborn/matplotlib palette name for categorical data.
        colormap:     Matplotlib colormap name for continuous (numerical/gene) data.
        font_scale:   Relative font scale (1.0 = default). Applied multiplicatively.
        style:        Seaborn figure style ('ticks', 'whitegrid', 'darkgrid', 'white', 'dark').
        title:        Override plot title (default: color_field name).
        subtitle:     Optional second line shown below the title (e.g. dataset info).
    """
    _setup_style(style=style, font_scale=font_scale)
    fig, ax = plt.subplots(figsize=(width, height))

    # The embedding columns are always the last two (after cell_name)
    x_col = embedding_df.columns[-2]
    y_col = embedding_df.columns[-1]

    plot_df = embedding_df.copy()
    n_cells = len(plot_df)

    if color_df is not None and color_field:
        color_values = color_df.set_index('cell_name')[color_field]
        plot_df[color_field] = color_values.reindex(plot_df['cell_name'].values).values

        if color_type in ('numerical', 'gene'):
            vals = plot_df[color_field].values.astype(float)
            p5   = float(np.nanquantile(vals, 0.05))
            p50  = float(np.nanquantile(vals, 0.50))
            p95  = float(np.nanquantile(vals, 0.95))
            mean_val = float(np.nanmean(vals))
            norm = mcolors.Normalize(vmin=p5, vmax=p95)
            # Use matplotlib scatter directly for a guaranteed colorbar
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
            data=plot_df,
            x=x_col,
            y=y_col,
            linewidth=0,
            s=point_size,
            alpha=alpha,
            color='steelblue',
            ax=ax,
        )

    ax.set_xlabel(str(x_col).replace('dim_', 'UMAP '))
    ax.set_ylabel(str(y_col).replace('dim_', 'UMAP '))

    main_title = title or (color_field or 'UMAP')
    cell_str = f'n\u202f=\u202f{n_cells:,}'
    if subtitle:
        full_title = f'{main_title}  ({cell_str})\n{subtitle}'
    else:
        full_title = f'{main_title}  ({cell_str})'
    ax.set_title(full_title)

    sns.despine(ax=ax)

    return _render_png(fig, dpi)


def _enrich_categorical_legend(
    ax: plt.Axes,
    plot_df: pd.DataFrame,
    color_field: str,
) -> None:
    """Replace plain category labels in the legend with label (count, pct) form.

    Also positions the legend: outside the axes when there are many categories,
    inside (upper-right) when few.
    """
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
            title=color_field, title_fontsize=10,
            frameon=False,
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
) -> bytes:
    """Expression distribution for one gene: ecdf, kde, or histogram.

    Args:
        data_df:    DataFrame with at least [cell_name, <gene_field>].
        gene_field: Gene (column) name.
        plot_type:  'ecdf' | 'kde' | 'histogram'.
        bins:       Number of histogram bins (ignored for ecdf/kde).
        width, height: Figure size in inches.
        dpi:        Output resolution.
        color:      Line/bar fill colour.
        font_scale: Relative font scale (1.0 = default).
        style:      Seaborn figure style.
        title:      Override plot title.
        subtitle:   Optional second line shown below the title.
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
    main_title = title or f'{gene_field} ({plot_type})'
    cell_str = f'n\u202f=\u202f{n_cells:,}'
    if subtitle:
        ax.set_title(f'{main_title}  ({cell_str})\n{subtitle}')
    else:
        ax.set_title(f'{main_title}  ({cell_str})')
    sns.despine(ax=ax)

    return _render_png(fig, dpi)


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
) -> bytes:
    """Values grouped by a categorical field.

    Args:
        data_df:    DataFrame with [cell_name, cat_field, (y_field)].
        cat_field:  Categorical column to group by.
        y_field:    Gene or numerical column for Y axis (None → cell counts).
        y_type:     'count' | 'gene' | 'numerical'.
        plot_type:  'bar' | 'box' | 'violin'.
        width, height: Figure size in inches.
        dpi:        Output resolution.
        palette:    Colour palette for category bars.
        font_scale: Relative font scale (1.0 = default).
        style:      Seaborn figure style.
        title:      Override plot title.
        subtitle:   Optional second line shown below the title.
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
        # Annotate each bar with count + percentage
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
        # Enrich x-tick labels with n per group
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

    main_title = title or auto_title
    cell_str = f'n\u202f=\u202f{n_cells:,}'
    if subtitle:
        ax.set_title(f'{main_title}  ({cell_str})\n{subtitle}')
    else:
        ax.set_title(f'{main_title}  ({cell_str})')

    sns.despine(ax=ax)
    fig.tight_layout()

    return _render_png(fig, dpi)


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
        dpi:        Output resolution.
        color:      Line/bar colour for ungrouped plots.
        palette:    Colour palette for grouped (categorical) plots.
        font_scale: Relative font scale (1.0 = default).
        style:      Seaborn figure style.
        title:      Override plot title.
        subtitle:   Optional second line shown below the title.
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

    main_title = title or auto_title
    cell_str = f'n\u202f=\u202f{n_cells:,}'
    if subtitle:
        ax.set_title(f'{main_title}  ({cell_str})\n{subtitle}')
    else:
        ax.set_title(f'{main_title}  ({cell_str})')

    sns.despine(ax=ax)
    if cat_field:
        fig.tight_layout()

    return _render_png(fig, dpi)


def _group_labels(
    data_df: pd.DataFrame,
    cat_field: str,
    cat_order: list,
) -> list:
    """Build x-tick labels of the form 'CellType\\n(n=1,234)' for grouped plots."""
    counts = data_df[cat_field].value_counts()
    return [f'{cat}\n(n\u202f=\u202f{counts.get(cat, 0):,})' for cat in cat_order]
