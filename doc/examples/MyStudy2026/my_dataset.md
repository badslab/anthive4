---
id: MYD                          # short id, unique in the collection (the dataset id becomes MS6/MYD)
title: Microglia, my own study   # shown in the web UI
version: 1.0.0
default_layer: X                 # the layer expression plots and gene stats use
layers_include: [X, counts]      # matrices to convert: X (log-normalised), counts (raw); never empty
obsm_include: [X_umap]           # embeddings (obsm keys) to convert
obscat_include: [cell_type, donor_id, sample]   # categorical obs columns to serve
obsnum_include: [n_counts, pct_mito]            # numeric obs columns to serve
---

Free text about the dataset, shown on its page.
