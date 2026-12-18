"""Replicate-count thresholds shared by the facet tests and ``ant ingest-check``.

One definition, so a dataset that passes the ingest check for "enough replicates
per facet level" is judged by the same numbers that decide whether
``bin/annot/ant-facet-test`` tests it.

Facet engine v3 (2026-10-06): test eligibility is the statistical minimum, not a
comfort level. Every tested cohort takes part in replication (no donor-count filter
for counting); the earlier dataset rule (at least 6 donors), the descriptive-only
rule (a level below 5 donors, a numeric facet below 10) and the Braak minimum of 6
donors are gone as blockers. What stays is what the statistics need:

* two-group facets: at least ``MIN_REPLICATES_PER_LEVEL`` (3) replicates per level;
* numeric facets (Braak, age): at least ``NUMERIC_MIN_REPLICATES`` (4) replicates with at
  least ``NUMERIC_MIN_DISTINCT`` (3) distinct values;
* the model keeps at least ``MIN_RESIDUAL_DF`` (4) residual degrees of freedom with covariates (the bare
  model needs ``MIN_TEST_RESIDUAL_DF`` = 2): when the
  covariates would take them, the covariates are dropped, never the test.

``N_LT5_THRESHOLD`` and ``NUMERIC_MIN_DONORS_FOR_P`` survive only as the informational
``small_sample`` flag of a unit (``n_lt5`` in the result files): a small unit is tested,
counted and flagged, never silenced.
"""
import math

#: Smallest number of cells for a donor x cell type sample to enter a test.
MIN_CELLS_PER_SAMPLE = 10
#: Replicates per level of a two-group facet needed for a test.
MIN_DONORS_PER_LEVEL = 3
MIN_REPLICATES_PER_LEVEL = MIN_DONORS_PER_LEVEL
#: Numeric facets (Braak, age): replicates with a value, and distinct values among them.
NUMERIC_MIN_REPLICATES = 4
NUMERIC_MIN_DISTINCT = 3
#: A dataset with fewer replicates than the smallest numeric test cannot be tested for any facet.
MIN_DONORS_DATASET = NUMERIC_MIN_REPLICATES
#: Residual degrees of freedom a model with covariates must keep (v3b: 4, was 2); covariates are dropped
#: before the test is, never the test.
MIN_RESIDUAL_DF = 4
#: Residual degrees of freedom the bare model (intercept and facet) needs at all: a two-group test from 3 per
#: level has 4, a trend from 4 replicates has 2. Below this the R script refuses the unit.
MIN_TEST_RESIDUAL_DF = 2
#: The p-value floor by ``replicate_unit`` (decided 2026-10-07): replicates per level of a two-group test and replicates
#: of a trend needed before a unit reports p, q and confidence intervals. Between the statistical minimum above (3 per
#: level, 4 for a trend) and the floor a unit is still fitted but reports estimate and SE only ("descriptive (below the
#: p-value floor)"). Donors vary far more than inbred animals, hence the higher floor.
P_FLOOR_PER_LEVEL_BY_UNIT = {'donor': 5, 'animal': 3, 'sample': 3}
P_FLOOR_NUMERIC_BY_UNIT = {'donor': 10, 'animal': 6, 'sample': 6}
#: A cohort with fewer analysed replicates than this is "small": it keeps counting towards m (every tested cohort
#: does) and is reported as ``n_small`` so the badge can say "m includes n cohorts below 20 donors".
SMALL_COHORT_REPLICATES = 20
#: Genes of a module that must be found in a dataset before it is scored or facet-tested (GitLab #25): ``ant-score``,
#: ``ant-score-ext``, both variants of ``ant-facet-test-modules`` and ``ant-donor-variability``. A 1 or 2 gene "module"
#: is a single-gene score and does not belong in a module BH family. (``ant-ucell`` keeps its own, stricter --min-n 5.)
MIN_MODULE_GENES = 3
#: Strong tier of the effect threshold: log2(1.25) (a 25 percent change), per Braak stage / per decade scaled as tau.
STRONG_FACTOR = 1.25
#: Genomic inflation factor above which a unit is flagged ``inflated`` (median chi-square of the p values / 0.4549).
LAMBDA_INFLATED = 1.3
#: Donors younger than this (years) leave the age facet (default; a dataset's ``facet_min_age: {age: N}`` wins).
AGE_FACET_MIN_AGE = 60


def min_per_level(replicate_unit=None):
    """Replicates per level a two-group unit needs to be fitted at all (the statistical minimum, any unit)."""
    return MIN_DONORS_PER_LEVEL


def min_numeric(replicate_unit=None):
    """Replicates a trend (Braak, age) needs to be fitted at all (the statistical minimum, any unit)."""
    return NUMERIC_MIN_REPLICATES


def p_floor_per_level(replicate_unit):
    """Replicates per level a two-group unit needs before it reports p values (donor 5, animal and sample 3)."""
    return P_FLOOR_PER_LEVEL_BY_UNIT.get(replicate_unit or '', P_FLOOR_PER_LEVEL_BY_UNIT['donor'])


def p_floor_numeric(replicate_unit):
    """Replicates a trend needs before it reports p values (donor 10, animal and sample 6), with 3 distinct values."""
    return P_FLOOR_NUMERIC_BY_UNIT.get(replicate_unit or '', P_FLOOR_NUMERIC_BY_UNIT['donor'])
#: Informational small-sample flag (never blocks): a level below this, or a numeric facet below the second value.
N_LT5_THRESHOLD = 5
NUMERIC_MIN_DONORS_FOR_P = 10
#: Age and PMI covariates need at least this many replicates in the unit (power rule, never blocks the test).
MIN_DONORS_FOR_AGE_PMI = 15
#: Share of replicates that must carry a covariate for it to enter the model.
MIN_COVARIATE_COVERAGE = 0.9
#: Numeric trend tests: the old Braak names, kept for callers that import them.
BRAAK_MIN_DONORS = NUMERIC_MIN_REPLICATES
BRAAK_MIN_DISTINCT = NUMERIC_MIN_DISTINCT

#: Effect gate of a replicated gene (limma treat tau): log2(1.1) for two-group contrasts, the same
#: 10 percent spread over three stages for a Braak slope, and 10 percent per decade for age.
#: Defined here so that the test tool, the result reader and the docs share one number.
TAU_TWO_GROUP = math.log2(1.1)
TAU_BRAAK_PER_STAGE = math.log2(1.1) / 3
TAU_AGE_PER_DECADE = math.log2(1.1)
#: Age is modelled per decade (age / 10); the coefficient is the log2 fold change per 10 years.
AGE_UNIT_YEARS = 10.0


def strong_tau(facet: str) -> float:
    """Strong-tier threshold (log2 of a 25 percent change, scaled like ``gate_tau``: per stage, per decade)."""
    return gate_tau(facet) * math.log2(STRONG_FACTOR) / math.log2(1.1)


def gate_tau(facet: str) -> float:
    """Effect-gate threshold (log2 fold change) of a gene facet: per Braak stage, per decade of age or per contrast."""
    return {'braak': TAU_BRAAK_PER_STAGE, 'age': TAU_AGE_PER_DECADE, 'age_adjusted': TAU_AGE_PER_DECADE,
            'apoe4_dose': TAU_TWO_GROUP / 2.0}.get(facet, TAU_TWO_GROUP)   # apoe4_dose: per e4 allele, 10 percent over two


#: Effect gate of a replicated module, in standard deviations (SD) of the donor-level score, per facet unit
#: (decided 2026-10-09, review of the flat 0.2 gate): 0.2 SD for a two-group contrast, 0.2 / 3 SD per Braak stage
#: (the same size spread over three stages), 0.2 SD per decade of age, 0.1 SD per APOE e4 allele (two alleles
#: span the same 0.2 SD). A cohort carries the gate when the LOWER bound of the 95 percent confidence interval of
#: its standardised effect, in the replicated direction, reaches the number (not the point estimate: the flat point
#: gate passed 26 to 43 percent of null tests in cohorts of fewer than 20 donors).
MODULE_STD_EFFECT_GATE = 0.2
MODULE_GATE_PER_BRAAK_STAGE = MODULE_STD_EFFECT_GATE / 3
MODULE_GATE_PER_DECADE = MODULE_STD_EFFECT_GATE
MODULE_GATE_PER_E4_ALLELE = MODULE_STD_EFFECT_GATE / 2
#: Residual degrees of freedom from which the parametric (t test) p value of a module unit is trusted and used for
#: replication; below it the permutation p value is used (decided 2026-10-09). The other one stays served as a check.
MODULE_PARAMETRIC_MIN_DF = 30
#: A cohort of a two-group facet with fewer replicates than this in its smaller level is flagged ``small``
#: (flag only; the cohort still counts towards m).
SMALL_LEVEL_REPLICATES = 10

# ── significance and test parameters shared by the facet tools and the readers (GitLab #88) ──────────────────
#: FDR level of every facet call (gene and module tables, volcano colour, replication tiers).
Q_THRESHOLD = 0.05
#: Default label shuffles of the module permutation test (was 1,000 until 2026-10-05).
N_PERMUTATIONS = 10000
#: Smallest permutation p value N_PERMUTATIONS shuffles can give; a parametric p below it is floored before
#: the two p values of a module are compared.
PERMUTATION_P_FLOOR = 1.0 / (N_PERMUTATIONS + 1)
#: The parametric and the permutation p values of a module disagree strongly when they differ by this factor
#: (after the floor) and the smaller one is below ``P_DISAGREE_ALPHA``.
P_DISAGREE_FOLD = 10.0
P_DISAGREE_ALPHA = 0.05
#: A unit is flagged (``p_check_flag``) when at least this share of its modules disagree strongly.
UNIT_P_CHECK_FRACTION = 0.10
#: Standardised effect at which both module variants (A and B) must reach the gate for an opposite-sign call
#: to count.
AB_EFFECT = 0.2
#: Significance level of the cell type composition test of ``ant-facet-test``.
COMPOSITION_ALPHA = 0.05
#: Braak stage at or above which a donor is "high" in the threshold sensitivity contrast (III or more).
BRAAK_HIGH_FROM = 3
#: Control genes per module gene in the score_genes-style scoring of the module tools (scanpy's default).
CTRL_SIZE = 50
#: Smallest fraction of a sample's cells that must carry a module score (variant A, the scores sidecar). A module
#: whose least covered sample of a unit is below it (``min_score_coverage``) is fitted and written, but left out of
#: the unit's BH family (q NaN, ``low_coverage`` true) and out of the module replication (GitLab #26).
MIN_SCORE_COVERAGE = 0.9


def module_gate(facet: str) -> float:
    """Effect gate of a module facet in SD of the donor-level score: per Braak stage, per decade, per e4 allele or per contrast."""
    return {'braak': MODULE_GATE_PER_BRAAK_STAGE, 'age': MODULE_GATE_PER_DECADE,
            'age_adjusted': MODULE_GATE_PER_DECADE, 'apoe4_dose': MODULE_GATE_PER_E4_ALLELE}.get(
                facet, MODULE_STD_EFFECT_GATE)


def module_gate_words(facet: str) -> str:
    """Plain wording of ``module_gate(facet)`` for the views."""
    unit = {'braak': ' per Braak stage', 'age': ' per decade of age', 'age_adjusted': ' per decade of age',
            'apoe4_dose': ' per APOE e4 allele'}.get(facet, '')
    return f'{module_gate(facet):.3g} standard deviations of the donor-level score{unit} (lower 95% confidence bound)'

__all__ = [
    'MIN_CELLS_PER_SAMPLE', 'MIN_DONORS_DATASET', 'MIN_DONORS_PER_LEVEL', 'MIN_REPLICATES_PER_LEVEL',
    'N_LT5_THRESHOLD', 'NUMERIC_MIN_DONORS_FOR_P', 'NUMERIC_MIN_REPLICATES', 'NUMERIC_MIN_DISTINCT',
    'MIN_RESIDUAL_DF', 'MIN_TEST_RESIDUAL_DF', 'P_FLOOR_PER_LEVEL_BY_UNIT', 'P_FLOOR_NUMERIC_BY_UNIT', 'SMALL_COHORT_REPLICATES', 'STRONG_FACTOR',
    'p_floor_per_level', 'p_floor_numeric',
    'LAMBDA_INFLATED', 'AGE_FACET_MIN_AGE', 'min_per_level', 'min_numeric', 'MIN_DONORS_FOR_AGE_PMI', 'MIN_COVARIATE_COVERAGE', 'BRAAK_MIN_DONORS',
    'BRAAK_MIN_DISTINCT', 'TAU_TWO_GROUP', 'TAU_BRAAK_PER_STAGE', 'TAU_AGE_PER_DECADE', 'AGE_UNIT_YEARS',
    'MODULE_STD_EFFECT_GATE', 'MIN_MODULE_GENES', 'gate_tau', 'strong_tau',   # the module gates (``module_gate``) are used by the module tool and reader only
]
