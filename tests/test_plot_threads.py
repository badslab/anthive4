"""Plot renders from several threads do not share pyplot state (GitLab #106)."""
import threading
import warnings

import matplotlib
import numpy as np
import pandas as pd

import plotting


def test_public_plot_functions_are_serialised_and_restore_rcparams():
    names = [name for name in dir(plotting) if name.startswith('plot_') and callable(getattr(plotting, name))]
    assert names and all(getattr(getattr(plotting, name), '__wrapped__', None) for name in names)
    before = dict(matplotlib.rcParams)
    plotting._one_render_at_a_time(lambda: plotting._setup_style('DejaVu Serif', 30))()
    assert matplotlib.rcParams['font.size'] == before['font.size']


def test_no_colorbar_goes_through_the_global_figure():
    source = open(plotting.__file__).read()
    assert 'plt.colorbar(' not in source


def test_concurrent_wrapped_renders_raise_no_figure_warnings():
    def render():
        fig, ax = plotting.plt.subplots()
        image = ax.scatter(np.arange(50), np.arange(50), c=np.arange(50))
        ax.figure.colorbar(image, ax=ax)
        plotting.plt.close(fig)

    wrapped = plotting._one_render_at_a_time(render)
    with warnings.catch_warnings():
        warnings.simplefilter('error')
        threads = [threading.Thread(target=wrapped) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
