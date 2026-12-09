"""
Strategy Registry — loads and validates all approved strategy implementations.
The execution engine calls get_approved_strategies() to get the active set.
"""

import importlib
import os
import sys
import logging
from typing import Dict, List, Optional
from pathlib import Path

logger = logging.getLogger(__name__)

# Map strategy DB id → Python class
# Canonical IDs (no numeric prefix)
_IMPL_MAP = {
    'max_pain':          ('strategies.implementations.s5_max_pain',          'MaxPainGravity'),
    'dual_momentum':     ('strategies.implementations.s09_dual_momentum',     'DualMomentum'),
    'quality_value':     ('strategies.implementations.s10_quality_value',     'QualityValue'),
    'insider_cluster_buy': ('strategies.implementations.s12_insider', 'InsiderClusterBuy'),
    'iv_rv_arb':         ('strategies.implementations.s15_iv_rv_arb',         'IVRVArb'),
    'jt_momentum_12mo':  ('strategies.implementations.S_custom_jt_momentum_12mo', 'JTMomentum12Mo'),
    'S_momentum_delayed_overreaction': ('strategies.implementations.s_momentum_delayed_overreaction', 'MomentumDelayedOverreaction'),
    'S_stock_bond_corr_crash_warning': ('strategies.implementations.S_stock_bond_corr_crash_warning', 'StockBondCorrCrashWarning'),
    # S-HV7  S-HV12: hardcoded HV strategies (zero LLM tokens)
    'S_HV7_iv_crush_fade':           ('strategies.implementations.shv7_iv_crush_fade',            'IVCrushFade'),
    'S_HV8_gamma_theta_carry':       ('strategies.implementations.shv8_gamma_theta_carry',        'GammaThetaCarry'),
    'S_HV9_rv_momentum_div':         ('strategies.implementations.shv9_rv_momentum_div',          'RVMomentumDivergence'),
    'S_HV10_triple_gate_fear':       ('strategies.implementations.shv10_triple_gate_fear',        'TripleGateFear'),
    'S_HV11_cross_stock_dispersion': ('strategies.implementations.shv11_cross_stock_dispersion',  'CrossStockDispersion'),
    'S_HV12_vrp_normalization':      ('strategies.implementations.shv12_vrp_normalization',       'VRPNormalization'),
    # Legacy aliases — keeps existing DB signal records valid
    'S5_max_pain':       ('strategies.implementations.s5_max_pain',          'MaxPainGravity'),
    'S9_dual_momentum':  ('strategies.implementations.s09_dual_momentum',     'DualMomentum'),
    'S10_quality_value': ('strategies.implementations.s10_quality_value',     'QualityValue'),
    'S12_insider':       ('strategies.implementations.s12_insider', 'InsiderClusterBuy'),
    'S15_insider_opportunistic_short': ('strategies.implementations.s15_insider_opportunistic_short', 'OpportunisticInsiderShort'),
    'S15_iv_rv_arb':     ('strategies.implementations.s15_iv_rv_arb',         'IVRVArb'),
    'S_custom_jt_momentum_12mo': ('strategies.implementations.S_custom_jt_momentum_12mo', 'JTMomentum12Mo'),
    'S23_regime_momentum':      ('strategies.implementations.S23_regime_momentum',      'RegimeMomentumStrategy'),
    'S24_52wk_high_proximity':  ('strategies.implementations.S24_52wk_high_proximity',  'FiftyTwoWeekHighProximityStrategy'),
    'S25_dual_momentum':        ('strategies.implementations.S25_dual_momentum',         'DualMomentum'),
    'S25_dual_momentum_v2':     ('strategies.implementations.S25_dual_momentum',         'DualMomentum'),
    # Cross-sector corroboration (2026-05-29). ① passed the equity gate (Sharpe 0.96 / MaxDD
    # 17.3% on 2024-04-22..2026-04-22; base-only -0.47 → strong PCR-corroboration lift).
    # ② sector-flow NOT registered (failed gate, all modes negative).
    # ③ news-sentiment PASSED on real backfilled news (Sharpe 0.996 / MaxDD 11.8% / +49.6% over
    # 2022-11-15..2026-04-30, 29439 trades; positive in every regime). NEWS-ONLY (live adds social).
    'S_options_flow_confirmed_momentum': ('strategies.implementations.S_options_flow_confirmed_momentum', 'OptionsFlowConfirmedMomentum'),
    'S_news_sentiment_long_short': ('strategies.implementations.S_news_sentiment_long_short', 'NewsSentimentLongShort'),
        'S_HV13_call_put_iv_spread': ('strategies.implementations.shv13_call_put_iv_spread', 'CallPutIVSpread'),
        'S_HV14_otm_skew_factor':      ('strategies.implementations.shv14_otm_skew_factor',      'OTMSkewFactor'),
        'S_HV15_iv_term_structure':    ('strategies.implementations.shv15_iv_term_structure',    'IVTermStructure'),
        'S_HV16_gex_regime':           ('strategies.implementations.shv16_gex_regime',           'GEXRegime'),
        'S_HV17_earnings_straddle_fade': ('strategies.implementations.shv17_earnings_straddle_fade', 'EarningsStraddleFade'),
        'S_HV19_iv_surface_tilt':      ('strategies.implementations.shv19_iv_surface_tilt',      'IVSurfaceTilt'),
        'S_HV20_iv_dispersion_reversion': ('strategies.implementations.shv20_iv_dispersion_reversion', 'IVDispersionReversion'),
    'S1_event_driven_new_news':       ('strategies.implementations.s1_event_driven_new_news',       'EventDrivenNewNews'),
    'S_markov_frontier_regimes':      ('strategies.implementations.S_markov_frontier_regimes',      'MarkovFrontierRegimes'),
    'S_markov_switching_qqq_crash_timing': ('strategies.implementations.S_markov_switching_qqq_crash_timing', 'MarkovSwitchingQqqCrashTiming'),
    # Zajac & Dyrek 2026: 2-state Markov-switching-variance fit (constant mean, expanding-then-capped window), posterior-blended-variance half-Kelly sizing on QQQ, continuous shrink + FLAT only above 0.75 (variant 2 of 2)
    'S_markov_switching_qqq_crash_timing_tv2': ('strategies.implementations.S_markov_switching_qqq_crash_timing_tv2', 'MarkovSwitchingQqqCrashTimingTv2'),
    'S_regime_specialist_vol':        ('strategies.implementations.S_regime_specialist_vol',        'RegimeSpecialistVol'),
    'S_epistemic_rank_gate':          ('strategies.implementations.S_epistemic_rank_gate',          'EpistemicRankGate'),
    'S_price_path_convexity':         ('strategies.implementations.S_price_path_convexity',         'PricePathConvexity'),
    'S_robust_minimum_variance_hedge': ('strategies.implementations.S_robust_minimum_variance_hedge', 'RobustMinimumVarianceHedge'),
    'S_skewness_dispersion_macro':     ('strategies.implementations.S_skewness_dispersion_macro',     'SkewnessDispersionMacro'),
    'S_quantum_rebalance_qaoa':        ('strategies.implementations.S_quantum_rebalance_qaoa',        'QuantumRebalanceQAOA'),
    'S_alpha191_lasso_crossmarket':    ('strategies.implementations.S_alpha191_lasso_crossmarket',    'Alpha191LassoCrossMarket'),
    'S_barbell_trend_horizon':         ('strategies.implementations.S_barbell_trend_horizon',         'BarbellTrendHorizon'),
    'S_nonstationarity_adaptive_selection': ('strategies.implementations.S_nonstationarity_adaptive_selection', 'NonStationarityAdaptiveSelection'),
    'S_local_global_balance':              ('strategies.implementations.S_local_global_balance',              'LocalGlobalBalance'),
    # Transitioning-regime specialists (Phases 1–4)
    'S_tr_01_vvix_early_warning':          ('strategies.implementations.S_tr_01_vvix_early_warning',          'VVIXEarlyWarning'),
    'S_tr_02_hurst_regime_flip':           ('strategies.implementations.S_tr_02_hurst_regime_flip',           'HurstRegimeFlip'),
    'S_tr_03_bocpd_change_point':          ('strategies.implementations.S_tr_03_bocpd_change_point',          'BOCPDChangePoint'),
    'S_tr_04_intraday_spy_momentum':       ('strategies.implementations.S_tr_04_intraday_spy_momentum',       'IntradaySPYMomentum'),
    'S_tr_06_eod_reversal':                ('strategies.implementations.S_tr_06_eod_reversal',                'EODCrossSectionalReversal'),
    'S21_iv_hv_spread':                   ('strategies.implementations.S21_iv_hv_spread',                    'IVHVSpread'),
    'S_sparse_basis_pursuit_sdf':         ('strategies.implementations.S_sparse_basis_pursuit_sdf',          'SparseBasisPursuitSdf'),
    'S_pe_multiple_threshold_reversion':  ('strategies.implementations.S_pe_multiple_threshold_reversion',   'PeMultipleThresholdReversion'),
    'S_pe_multiple_threshold_reversion_tv2': ('strategies.implementations.S_pe_multiple_threshold_reversion_tv2', 'PeMultipleThresholdReversionTv2'),
    'S_gdx_gmm_regime_timing':             ('strategies.implementations.S_gdx_gmm_regime_timing',             'GdxGmmRegimeTiming'),
    'S_gdx_gmm_regime_timing_tv2':         ('strategies.implementations.S_gdx_gmm_regime_timing_tv2',         'GdxGmmRegimeTimingTv2'),
    'S_anchored_regime_hmm_allocation':    ('strategies.implementations.S_anchored_regime_hmm_allocation',    'AnchoredRegimeHmmAllocation'),
    # ── Top-10 cohort (2026-04) — shimmering-skipping-engelbart plan-ID ──
    'S_HV13_call_put_iv_spread_cohort2026':   ('strategies.implementations.shv13_call_put_iv_spread_cohort2026',   'CallPutIVSpread'),
    'S_HV14_otm_skew_factor_cohort2026':      ('strategies.implementations.shv14_otm_skew_factor_cohort2026',      'OTMSkewFactor'),
    'S_HV15_iv_term_structure_cohort2026':    ('strategies.implementations.shv15_iv_term_structure_cohort2026',    'IVTermStructureSlope'),
    'S_HV17_earnings_straddle_fade_cohort2026': ('strategies.implementations.shv17_earnings_straddle_fade_cohort2026', 'EarningsStraddleFade'),
    'S_HV20_iv_dispersion_reversion_cohort2026': ('strategies.implementations.shv20_iv_dispersion_reversion_cohort2026', 'IVDispersionReversion'),
    'S_TR01_vvix_early_warning':              ('strategies.implementations.str01_vvix_early_warning',              'VVIXEarlyWarning'),
    'S_TR02_hurst_regime_flip':               ('strategies.implementations.str02_hurst_regime_flip',               'HurstRegimeFlip'),
    'S_TR03_bocpd':                           ('strategies.implementations.str03_bocpd',                           'BOCPDDetector'),
    'S_TR04_zarattini_intraday_spy':          ('strategies.implementations.str04_zarattini_intraday_spy',          'ZarattiniIntradaySPY'),
    'S_TR06_baltussen_eod_reversal':          ('strategies.implementations.str06_baltussen_eod_reversal',          'BaltussenEODReversal'),
    'low_volatility_us':                      ('strategies.implementations.low_volatility_us',                      'LowVolatilityUS'),
    'S_low_volatility_us_gk63':               ('strategies.implementations.S_low_volatility_us_gk63',               'LowVolatilityUSGK63'),
    'S_cross_sectional_price_momentum':       ('strategies.implementations.S_cross_sectional_price_momentum',       'CrossSectionalPriceMomentum'),
    'S_diversified_risk_perception_es':       ('strategies.implementations.S_diversified_risk_perception_es',       'DiversifiedRiskPerceptionEs'),
    'S_diversified_risk_perception_es_tv2':   ('strategies.implementations.S_diversified_risk_perception_es_tv2',   'DiversifiedRiskPerceptionEsTv2'),
    'S_pairs_trading_jump_diffusion_intraday': ('strategies.implementations.S_pairs_trading_jump_diffusion_intraday', 'PairsTradingJumpDiffusionIntraday'),
    'S_retail_dip_buy_lag_tv2':                ('strategies.implementations.S_retail_dip_buy_lag_tv2',                'RetailDipBuyLagTv2'),
    # Task D3: sector cointegration pairs — offline EG/FDR-gated pair ledger, live z-score edge-trigger entries
    'S_coint_pairs_sector_v2': ('strategies.implementations.S_coint_pairs_sector_v2', 'CointPairsSectorV2'),
    'S_ivol_mispricing_asymmetry': ('strategies.implementations.s_ivol_mispricing_asymmetry', 'IvolMispricingAsymmetry'),
    'S_conditional_coskewness_factor': ('strategies.implementations.S_conditional_coskewness_factor', 'ConditionalCoskewnessFactor'),
    'S_daily_high_ml_classifier':      ('strategies.implementations.S_daily_high_ml_classifier',      'DailyHighMLClassifier'),
    'S_extreme_intraday_reversal_nasdaq': ('strategies.implementations.S_extreme_intraday_reversal_nasdaq', 'ExtremeIntradayReversalNasdaq'),
    'S_volume_return_autocorr_lmsw': ('strategies.implementations.S_volume_return_autocorr_lmsw', 'VolumeReturnAutocorrLMSW'),
    'S_long_term_price_reversal':    ('strategies.implementations.S_long_term_price_reversal',    'LongTermPriceReversal'),
    'S_fama_french_five_factor':     ('strategies.implementations.S_fama_french_five_factor',     'FamaFrenchFiveFactor'),
    'S_fade_quarterly_theory_q2':     ('strategies.implementations.S_fade_quarterly_theory_q2',     'FadeQuarterlyTheoryQ2'),
    'S_index_trend_filtered_orb':     ('strategies.implementations.S_index_trend_filtered_orb',     'IndexTrendFilteredORB'),
    'S_five_min_orb_sp500':     ('strategies.implementations.S_five_min_orb_sp500',     'FiveMinORBSP500'),
    'S_renko_kagi_pairs_spread':     ('strategies.implementations.S_renko_kagi_pairs_spread',     'RenkoKagiPairsSpread'),
    'S_expected_idiosyncratic_skewness': ('strategies.implementations.S_expected_idiosyncratic_skewness', 'ExpectedIdiosyncraticSkewness'),
    'S_partial_cointegration_pairs': ('strategies.implementations.S_partial_cointegration_pairs', 'PartialCointegrationPairs'),
    'S_pairs_trading_min_distance':  ('strategies.implementations.S_pairs_trading_min_distance',  'PairsTradingMinDistance'),
    'S_least_squares_risk_parity':   ('strategies.implementations.S_least_squares_risk_parity',    'LeastSquaresRiskParity'),
    'S_sparse_cca_mean_revert':      ('strategies.implementations.S_sparse_cca_mean_revert',         'SparseCCAMeanRevert'),
    'S_institutional_lead_lag':      ('strategies.implementations.S_institutional_lead_lag',          'InstitutionalLeadLag'),
    'S_pairs_cointegration_copula':  ('strategies.implementations.S_pairs_cointegration_copula',  'PairsCointegrationCopula'),
    'S_ma_tsmom_crossover':          ('strategies.implementations.S_ma_tsmom_crossover',          'MATSMOMCrossover'),
    'S_pca_etf_stat_arb_reversion':  ('strategies.implementations.S_pca_etf_stat_arb_reversion',  'PCAETFStatArbReversion'),
    'S_price_earnings_momentum_drift': ('strategies.implementations.s_price_earnings_momentum_drift', 'PriceEarningsMomentumDrift'),
    'S_3d_pca_characteristic_factors': ('strategies.implementations.S_3d_pca_characteristic_factors', 'ThreeDPCACharacteristicFactors'),
    'S_bankruptcy_risk_anomaly': ('strategies.implementations.S_bankruptcy_risk_anomaly', 'BankruptcyRiskAnomaly'),
    'S_quality_adjusted_size': ('strategies.implementations.S_quality_adjusted_size', 'QualityAdjustedSize'),
    'S_risk_neutral_skew_cross_section': ('strategies.implementations.S_risk_neutral_skew_cross_section', 'RiskNeutralSkewCrossSection'),
    'S22_quality_momentum': ('strategies.implementations.S22_quality_momentum', 'S22QualityMomentum'),
    'S_fear_index_return_prediction': ('strategies.implementations.S_fear_index_return_prediction', 'FearIndexReturnPrediction'),
    'S_vix_conditioned_short_reversal': ('strategies.implementations.S_vix_conditioned_short_reversal', 'VixConditionedShortReversal'),
    'S_q_theory_investment_growth':     ('strategies.implementations.S_q_theory_investment_growth',     'QTheoryInvestmentGrowth'),
    'S_macro_risk_momentum_ip_beta':    ('strategies.implementations.S_macro_risk_momentum_ip_beta',    'MacroRiskMomentumIPBeta'),
    'S_path_dependent_vol_pdv':         ('strategies.implementations.S_path_dependent_vol_pdv',         'PathDependentVolPDV'),
    'S_industry_momentum_moskowitz':    ('strategies.implementations.S_industry_momentum_moskowitz',    'IndustryMomentumMoskowitz'),
    'S_vp_macd_index_sensitivity':      ('strategies.implementations.S_vp_macd_index_sensitivity',      'VPMACDIndexSensitivity'),
    'S_crisp_signal_aware_hrp':         ('strategies.implementations.S_crisp_signal_aware_hrp',         'CrispSignalAwareHRP'),
    'S_czar_loss_btc_directional':      ('strategies.implementations.S_czar_loss_btc_directional',      'CzarLossBtcDirectional'),
    'S_sector_neutral_debt_equity':      ('strategies.implementations.S_sector_neutral_debt_equity',      'SectorNeutralDebtEquity'),
    'S_crypto_time_series_momentum':    ('strategies.implementations.S_crypto_time_series_momentum',    'CryptoTimeSeriesMomentum'),
    'S_window_dress_loser_reversal':    ('strategies.implementations.S_window_dress_loser_reversal',    'WindowDressLoserReversal'),
    'S_random_coefficient_beta_instability': ('strategies.implementations.S_random_coefficient_beta_instability', 'RandomCoefficientBetaInstability'),
    'S_micro_alpha_elastic_net':         ('strategies.implementations.S_micro_alpha_elastic_net',         'MicroAlphaElasticNet'),
    'S_option_implied_tail_premium':    ('strategies.implementations.S_option_implied_tail_premium',    'OptionImpliedTailPremium'),
    'S_september_seasonal_weakness':    ('strategies.implementations.S_september_seasonal_weakness',    'SeptemberSeasonalWeakness'),
    'momentum_12_1':                    ('strategies.implementations.momentum_12_1',                    'Momentum12_1'),
    'S_intl_momentum_attention_regime': ('strategies.implementations.S_intl_momentum_attention_regime', 'IntlMomentumAttentionRegime'),
    'S_constrained_gmv_vcv_dynamics':   ('strategies.implementations.S_constrained_gmv_vcv_dynamics',   'ConstrainedGMVVCVDynamics'),
    'S_tda_topological_risk_portfolio': ('strategies.implementations.S_tda_topological_risk_portfolio', 'TdaTopologicalRiskPortfolio'),
    'S_ptree_panel_tangency':           ('strategies.implementations.S_ptree_panel_tangency',           'PTreePanelTangency'),
    'S_thgnn_correlation_basket':       ('strategies.implementations.s_thgnn_correlation_basket',       'THGNNCorrelationBasket'),
    'S_reversal_momentum_transition_earnings': ('strategies.implementations.S_reversal_momentum_transition_earnings', 'ReversalMomentumTransitionEarnings'),
    'S_transitioning_overbought_revert': ('strategies.implementations.S_transitioning_overbought_revert', 'TransitioningOverboughtRevert'),
    'S_ap_tree_cross_section_sdf': ('strategies.implementations.S_ap_tree_cross_section_sdf', 'APTreeCrossSectionSDF'),
    'S_abnormal_accruals_earnings_quality': ('strategies.implementations.S_abnormal_accruals_earnings_quality', 'AbnormalAccrualsEarningsQuality'),
    'S_motif_orbit_spillover_portfolio': ('strategies.implementations.S_motif_orbit_spillover_portfolio', 'MotifOrbitSpilloverPortfolio'),
    'S_btc_gold_dual_momentum_rotation': ('strategies.implementations.S_btc_gold_dual_momentum_rotation', 'BtcGoldDualMomentumRotation'),
    'S_p_index_eef_weekly_rotation': ('strategies.implementations.S_p_index_eef_weekly_rotation', 'PIndexEEFWeeklyRotation'),
    'S_empirical_bayes_shrinkage_mv': ('strategies.implementations.S_empirical_bayes_shrinkage_mv', 'EmpiricalBayesShrinkageMV'),
    'S_mvgarch_nig_crra_portfolio':   ('strategies.implementations.S_mvgarch_nig_crra_portfolio',   'MvGarchNigCrraPortfolio'),
    'S_bayes_stein_shrinkage_mvo':    ('strategies.implementations.S_bayes_stein_shrinkage_mvo',    'BayesSteinShrinkageMVO'),
    'S_visibility_graph_rsi':         ('strategies.implementations.S_visibility_graph_rsi',         'VisibilityGraphRSI'),
    'S_prism_vq_cross_section_factor': ('strategies.implementations.S_prism_vq_cross_section_factor', 'PrismVQCrossSectionFactor'),
    # Tier-B staging — awaiting data backfill; stubs return [] until gate clears
    'S_estimation_risk_three_fund':    ('strategies.implementations.s_estimation_risk_three_fund',    'S_estimation_risk_three_fund'),
    'S_earnings_news_specific_momentum': ('strategies.implementations.s_earnings_news_specific_momentum', 'S_earnings_news_specific_momentum'),
    'S_price_filter_rule_trend': ('strategies.implementations.S_price_filter_rule_trend', 'PriceFilterRuleTrend'),
    'S_ivol_cross_section_quintile': ('strategies.implementations.S_ivol_cross_section_quintile', 'IvolCrossSectionQuintile'),
    'S_labor_day_week_momentum_reversal': ('strategies.implementations.S_labor_day_week_momentum_reversal', 'LaborDayWeekMomentumReversal'),
    'S_financial_constraint_kz_factor': ('strategies.implementations.S_financial_constraint_kz_factor', 'FinancialConstraintKZFactor'),
    'S_january_btm_size_seasonal': ('strategies.implementations.S_january_btm_size_seasonal', 'JanuaryBTMSizeSeasonal'),
    # Heston & Sadka 2008: same-calendar-month return persistence — LONG top decile
    'S_same_month_seasonality': ('strategies.implementations.S_same_month_seasonality', 'SameMonthSeasonality'),
    'S_fama_french_three_factor_composite': ('strategies.implementations.S_fama_french_three_factor_composite', 'FamaFrenchThreeFactorComposite'),
    'S_spx_death_cross_contrarian_fade': ('strategies.implementations.S_spx_death_cross_contrarian_fade', 'SpxDeathCrossContrarianFade'),
    'S_growth_inflation_sector_timing':  ('strategies.implementations.S_growth_inflation_sector_timing',  'GrowthInflationSectorTiming'),
    # SP-3: commodity ETP momentum — reference strategy for instrument_class='etp' rails
    'S_commodity_etp_momentum':          ('strategies.implementations.S_commodity_etp_momentum',          'CommodityEtpMomentum'),
    # TradeQuantiX 2026 — pre-holiday drift in energy ETFs (USO/UGA/XLE/XOP)
    'S_holiday_seasonality_energy_etf':  ('strategies.implementations.S_holiday_seasonality_energy_etf',  'HolidaySeasonalityEnergyEtf'),
    # Kosch & Forsberg 2026 — commodity ETP seasonal rotation via OLS dummy-variable regression
    'S_commodity_seasonal_ssa_dvr':      ('strategies.implementations.S_commodity_seasonal_ssa_dvr',      'CommoditySeasonalSsaDvr'),
    # Volkova 2025 — linear regression channel mean-reversion on SPY
    'S_linreg_channel_trend':            ('strategies.implementations.S_linreg_channel_trend',            'LinRegChannelTrend'),
    # SP-3.1: BTC momentum — reference strategy for instrument_class='crypto' rails
    'S_btc_momentum':                    ('strategies.implementations.S_btc_momentum',                    'BtcMomentum'),
    # Zhang & Okoye (2026), The Refutation — negative-result port: naive Supertrend(10,3) flip on BTC
    'S_btc_supertrend_naive_flip':        ('strategies.implementations.S_btc_supertrend_naive_flip',       'SupertrendNaiveFlip'),
    # yuratrading.com (2026) — Donchian(20) breakout on BTC-USD with a realistic-cost breakout margin filter (variant 1 of 2)
    'S_btc_donchian_breakout_realistic_costs': ('strategies.implementations.S_btc_donchian_breakout_realistic_costs', 'BtcDonchianBreakoutRealisticCosts'),
    # yuratrading.com (2026) — Donchian(55) breakout on BTC-USD, 3-bar confirmed entry + ATR cost-haircut sizing (variant 2 of 2)
    'S_btc_donchian_breakout_realistic_costs_tv2': ('strategies.implementations.S_btc_donchian_breakout_realistic_costs_tv2', 'BtcDonchianBreakoutRealisticCostsTv2'),
    # Peng, Khushi, Poon (2026), CAST — cross-asset Kalman filter + uncertainty-penalized MPC drawdown control (variant 1 of 2)
    'S_cross_asset_kalman_mpc_drawdown':  ('strategies.implementations.S_cross_asset_kalman_mpc_drawdown',  'CrossAssetKalmanMpcDrawdown'),
    # SP-4 Phase 0: short straddle VRP — reference strategy for instrument_class='option' rails
    'S_short_straddle_vrp':              ('strategies.implementations.S_short_straddle_vrp',              'ShortStraddleVRP'),
    # Cotton (2026) — Schur-damped MV/HRP shrinkage portfolio
    'S_schur_damped_minvar_shrinkage':   ('strategies.implementations.S_schur_damped_minvar_shrinkage',   'SchurDampedMinVarShrinkage'),
    # Value + Momentum Everywhere — Asness, Moskowitz & Pedersen (2013)
    'S_value_momentum_everywhere':       ('strategies.implementations.S_value_momentum_everywhere',       'ValueMomentumEverywhere'),
    # Wang, Rachev & Fabozzi (2026) — smooth momentum x low-vol rank interaction
    'S_momentum_lowvol_interaction':     ('strategies.implementations.S_momentum_lowvol_interaction',     'MomentumLowVolInteraction'),
    'S_momentum_lowvol_interaction_tv2': ('strategies.implementations.S_momentum_lowvol_interaction_tv2', 'MomentumLowVolInteractionTv2'),
    # Ang et al. 2006 — idiosyncratic volatility puzzle
    'S_idiosyncratic_vol_puzzle':        ('strategies.implementations.s_idiosyncratic_vol_puzzle',        'IdiosyncraticVolPuzzle'),
    # DellaVigna & Pollet 2009: Friday earnings inattention drift (PEAD premium)
    'S_friday_earnings_inattention_drift': ('strategies.implementations.S_friday_earnings_inattention_drift', 'FridayEarningsInattentionDrift'),
    # Daniel & Titman 1997: characteristics cross-section (size + B/M long-short)
    'S_daniel_titman_characteristics_cross_section': ('strategies.implementations.S_daniel_titman_characteristics_cross_section', 'DanielTitmanCharacteristicsCrossSection'),
    # Hirshleifer, Lim & Teoh 2009: distraction hypothesis PEAD
    'S_earnings_distraction_pead': ('strategies.implementations.S_earnings_distraction_pead', 'EarningsDistractionPEAD'),
    # Fama & French 2008: NSI + accruals + momentum composite cross-sectional anomaly
    'S_fama_french_anomaly_dissection': ('strategies.implementations.S_fama_french_anomaly_dissection', 'FamaFrenchAnomalyDissection'),
    # Fama & French 1996: three-factor anomalies (HML + SMB composite long-short)
    'S_fama_french_three_factor_anomalies': ('strategies.implementations.S_fama_french_three_factor_anomalies', 'FamaFrenchThreeFactorAnomalies'),
    # Davis, Fama & French 2000: book-to-market value premium (B/M long-short, R3000)
    'S_book_to_market_value_premium': ('strategies.implementations.S_book_to_market_value_premium', 'BookToMarketValuePremium'),
    # Herculano 2026: Bayesian Parametric Portfolio Policy (L1-shrunk PPP coefficients)
    'S_bppp_bayesian_parametric_weights': ('strategies.implementations.S_bppp_bayesian_parametric_weights', 'BPPPBayesianParametricWeights'),
    # Meb Faber Tactical Yield: term/credit premium expanding-window percentile → IEF/LQD/cash
    'S_tactical_yield_credit_term_premium': ('strategies.implementations.S_tactical_yield_credit_term_premium', 'TacticalYieldCreditTermPremium'),
    # Tier-B staging — awaiting data backfill; stubs return [] until gate clears
    'S_bm_divy_market_timing':              ('strategies.implementations.s_bm_divy_market_timing',              'S_bm_divy_market_timing'),
    'S_rd_intensity_intangible_factor':     ('strategies.implementations.s_rd_intensity_intangible_factor',     'S_rd_intensity_intangible_factor'),
    'S_growth_defensive_smooth_score_timing': ('strategies.implementations.s_growth_defensive_smooth_score_timing', 'S_growth_defensive_smooth_score_timing'),
    # Chen, Tang, Yao & Zhou 2021: PLS composite investor attention index times SPY
    'S_investor_attention_market_timing': ('strategies.implementations.S_investor_attention_market_timing', 'InvestorAttentionMarketTiming'),
    # Marquering & Verbeek 2004: recursive OLS return+vol forecasts -> mean-variance weight on SPY
    'S_vol_conditional_market_timing': ('strategies.implementations.S_vol_conditional_market_timing', 'VolConditionalMarketTiming'),
    # Frazzini & Pedersen 2014: Betting Against Beta — long low-beta decile, short high-beta decile
    'S_ast_betting_against_beta_factor_in_stocks': ('strategies.implementations.S_ast_betting_against_beta_factor_in_stocks', 'BettingAgainstBetaFactorInStocks'),
    # Quantpedia: Asset Class Trend Following — 210-day SMA filter across 5-ETF basket
    'S_ast_asset_class_trend_following': ('strategies.implementations.S_ast_asset_class_trend_following', 'AssetClassTrendFollowing'),
    # Quantpedia: Value Factor CAPE Effect Within Countries — annual CAPE rotation across 25 country ETFs
    'S_ast_value_factor_effect_within_countries': ('strategies.implementations.S_ast_value_factor_effect_within_countries', 'AstValueFactorEffectWithinCountries'),
    # Asness, Moskowitz & Pedersen 2013: 12-1 momentum rotation across 11 multi-asset ETFs
    'S_ast_value_and_momentum_factors_across_asset_classes': ('strategies.implementations.S_ast_value_and_momentum_factors_across_asset_classes', 'AstValueAndMomentumFactorsAcrossAssetClasses'),
    # QuantPedia: Turn of the Month — long SPY last day of month, exit 3rd day of new month
    'S_ast_turn_of_the_month_in_equity_indexes': ('strategies.implementations.S_ast_turn_of_the_month_in_equity_indexes', 'AstTurnOfTheMonthInEquityIndexes'),
    # Stock Trader's Almanac: Midterm October Seasonality — long DIA literal Oct calendar month in midterm-election years, LOW_VOL/TRANSITIONING only
    'S_midterm_october_seasonality': ('strategies.implementations.S_midterm_october_seasonality', 'MidtermOctoberSeasonalityLiteral'),
    # Quantpedia: Trend Following Effect in Stocks — ATH-breakout + ATR(10) trailing stop
    'S_ast_trend_following_effect_in_stocks': ('strategies.implementations.S_ast_trend_following_effect_in_stocks', 'AstTrendFollowingEffectInStocks'),
    # Quantpedia: Short-Term Reversal in Stocks — weekly long/short cross-sectional reversal
    'S_ast_short_term_reversal_in_stocks': ('strategies.implementations.S_ast_short_term_reversal_in_stocks', 'AstShortTermReversalInStocks'),
    # Quantpedia: Momentum and Reversal combined with Volatility — long/short intersection of top-quintile 6M return + top-quintile realized vol
    'S_ast_momentum_and_reversal_combined_with_volatility_effect_in_stocks': ('strategies.implementations.S_ast_momentum_and_reversal_combined_with_volatility_effect_in_stocks', 'AstMomentumAndReversalCombinedWithVolatilityEffectInStocks'),
    # Quantpedia: Sector Momentum Rotational System — monthly top-3 252-day ROC rotation across 10 sector ETFs
    'S_ast_sector_momentum_rotational_system': ('strategies.implementations.S_ast_sector_momentum_rotational_system', 'SectorMomentumRotationalSystem'),
    # Beyond Passive Investing: Sector Trend Overlay — 12m-skip-1m TSMOM direction, inverse-vol sizing, one instrument per sector
    'S_sector_trend_overlay': ('strategies.implementations.S_sector_trend_overlay', 'SectorTrendOverlay'),
    # PortfolioOptimizer.io: Sharpe Stability Optimization — rank-weight long-only sleeve by temporal consistency of rolling-subperiod Sharpe (SSR), not raw Sharpe level
    'S_sharpe_stability_optimization': ('strategies.implementations.S_sharpe_stability_optimization', 'SharpeStabilityOptimization'),
    # Oxford/blueprint batch — impl files + manifest entries existed but _IMPL_MAP
    # wiring was never done, so all 30 were unimportable (12 live ones were
    # "dead live": manifest live, 0 registry rows, 0 signals ever). Wired
    # 2026-06-19 per operator. Live ones still need registry approval + weights
    # to actually trade; candidates stay candidate but are now backtestable.
    'oxf_adaptive_ma':            ('strategies.implementations.oxf_adaptive_ma',            'OxfAdaptiveMa'),
    'oxf_aroon_breakout':         ('strategies.implementations.oxf_aroon_breakout',         'OxfAroonBreakout'),
    'oxf_bollinger_momentum':     ('strategies.implementations.oxf_bollinger_momentum',     'OxfBollingerMomentum'),
    'oxf_bull_oops':              ('strategies.implementations.oxf_bull_oops',              'OxfBullOops'),
    'oxf_donchian_breakout':      ('strategies.implementations.oxf_donchian_breakout',      'OxfDonchianBreakout'),
    'oxf_dow_theory':             ('strategies.implementations.oxf_dow_theory',             'OxfDowTheory'),
    'oxf_dual_momentum_roc':      ('strategies.implementations.oxf_dual_momentum_roc',      'OxfDualMomentumRoc'),
    'oxf_false_breakout':         ('strategies.implementations.oxf_false_breakout',         'OxfFalseBreakout'),
    'oxf_frama':                  ('strategies.implementations.oxf_frama',                  'OxfFrama'),
    'oxf_gap_a':                  ('strategies.implementations.oxf_gap_a',                  'OxfGapA'),
    'oxf_greatest_swing_value':   ('strategies.implementations.oxf_greatest_swing_value',   'OxfGreatestSwingValue'),
    'oxf_heikin_ashi':            ('strategies.implementations.oxf_heikin_ashi',            'OxfHeikinAshi'),
    'oxf_hook':                   ('strategies.implementations.oxf_hook',                   'OxfHook'),
    'oxf_hull_ma':                ('strategies.implementations.oxf_hull_ma',                'OxfHullMa'),
    'oxf_keltner':                ('strategies.implementations.oxf_keltner',                'OxfKeltner'),
    'oxf_linreg_slope':           ('strategies.implementations.oxf_linreg_slope',           'OxfLinregSlope'),
    'oxf_livermore':              ('strategies.implementations.oxf_livermore',              'OxfLivermore'),
    'oxf_macd_zero':              ('strategies.implementations.oxf_macd_zero',              'OxfMacdZero'),
    'oxf_nr7':                    ('strategies.implementations.oxf_nr7',                    'OxfNR7'),
    'oxf_orbp_momentum':          ('strategies.implementations.oxf_orbp_momentum',          'OxfOrbpMomentum'),
    'oxf_price_momentum':         ('strategies.implementations.oxf_price_momentum',         'OxfPriceMomentum'),
    'oxf_ross_hook':              ('strategies.implementations.oxf_ross_hook',              'OxfRossHook'),
    'oxf_rsi2_meanrev':           ('strategies.implementations.oxf_rsi2_meanrev',           'OxfRsi2Meanrev'),
    'oxf_sma_filter':             ('strategies.implementations.oxf_sma_filter',             'OxfSmaFilter'),
    'oxf_smash_day_b':            ('strategies.implementations.oxf_smash_day_b',            'OxfSmashDayB'),
    'oxf_td_sequential':          ('strategies.implementations.oxf_td_sequential',          'OxfTdSequential'),
    'oxf_vortex':                 ('strategies.implementations.oxf_vortex',                 'OxfVortex'),
    'oxf_welles_wilder_breakout': ('strategies.implementations.oxf_welles_wilder_breakout', 'OxfWellesWilderBreakout'),
    'oxf_wyckoff_meanrev':        ('strategies.implementations.oxf_wyckoff_meanrev',        'OxfWyckoffMeanrev'),
    'oxf_zero_lag_ma':            ('strategies.implementations.oxf_zero_lag_ma',            'OxfZeroLagMa'),
    # Quantpedia: WTI-Brent spread mean reversion via USO/BNO ETF proxies
    'S_wti_brent_spread_mean_reversion': ('strategies.implementations.S_wti_brent_spread_mean_reversion', 'WtiBrentSpreadMeanReversion'),
    # Moskowitz, Ooi & Pedersen (2012): Time Series Momentum across 24 multi-asset ETFs
    'S_ast_time_series_momentum_effect': ('strategies.implementations.S_ast_time_series_momentum_effect', 'AstTimeSeriesMomentumEffect'),
    # Quantpedia: Skewness Effect in Commodities — monthly quintile sort on 252-day skewness across commodity ETFs
    'S_ast_skewness_effect_in_commodities': ('strategies.implementations.S_ast_skewness_effect_in_commodities', 'AstSkewnessEffectInCommodities'),
    # Longmore 2026: Triangulated stat arb — OLS spread across stock triplets, z-score mean reversion
    'S_triangulated_stat_arb_triplets': ('strategies.implementations.S_triangulated_stat_arb_triplets', 'TriangulatedStatArbTriplets'),
    # Safari & Schmidhuber 2026: quadratic trend-strength model forecasts next-day variance → vol-targeted long-short
    'S_trend_vol_quadratic_forecast': ('strategies.implementations.S_trend_vol_quadratic_forecast', 'TrendVolQuadraticForecast'),
    # Quantpedia: Return Asymmetry Effect in Commodity Futures — monthly long/short IE-ranked ETP proxies
    'S_ast_return_asymmetry_effect_in_commodity_futures': ('strategies.implementations.S_ast_return_asymmetry_effect_in_commodity_futures', 'ReturnAsymmetryEffectInCommodityFutures'),
    # Quantpedia: Rebalancing Premium in Cryptocurrencies — daily equal-weight rebalancing BTC-USD + ETH-USD
    'S_ast_rebalancing_premium_in_cryptocurrencies': ('strategies.implementations.S_ast_rebalancing_premium_in_cryptocurrencies', 'RebalancingPremiumInCryptocurrencies'),
    # quantish.io 2021: Kalman/Laguerre/EMA trend-alignment crossover, LONG-only on BTC-USD + ETH-USD
    'S_kalman_laguerre_trend_crossover': ('strategies.implementations.S_kalman_laguerre_trend_crossover', 'KalmanLaguerreTrendCrossover'),
    # Arratia & Gzyl 2026 (arXiv 2609.03552): Fermi-Dirac entropic two-stage factor replication, long-only tracking basket
    'S_entropic_factor_replication': ('strategies.implementations.S_entropic_factor_replication', 'EntropicFactorReplication'),
    # aligrithm.com 2026: dual momentum rotation between GLD/IBIT, 8-week lookback, 20% vol-targeted sizing
    'S_gold_ibit_dual_momentum_vol_capped': ('strategies.implementations.S_gold_ibit_dual_momentum_vol_capped', 'GoldIbitDualMomentumVolCapped'),
    # Quantpedia: Payday Anomaly — long SPY on monthly payday (15th or prior Friday), exit next day
    'S_ast_payday_anomaly': ('strategies.implementations.S_ast_payday_anomaly', 'AstPaydayAnomaly'),
    # Quantpedia: Pairs Trading with Country ETFs — mean-reversion long/short across 23 MSCI country ETFs + SPY
    'S_ast_pairs_trading_with_country_etfs': ('strategies.implementations.S_ast_pairs_trading_with_country_etfs', 'AstPairsTradingWithCountryEtfs'),
    # Quantpedia: Paired Switching — quarterly rotation between SPY and AGG based on 90-day trailing return
    'S_ast_paired_switching': ('strategies.implementations.S_ast_paired_switching', 'AstPairedSwitching'),
    # Zhao 2026: gradient-boosting insider purchase signals in microcap equities ($30M–$500M)
    'S_microcap_insider_purchase_momentum': ('strategies.implementations.S_microcap_insider_purchase_momentum', 'MicrocapInsiderPurchaseMomentum'),
    # Devanathan et al. 2026: proportional-control vol targeting on IVV/SPY ETP
    'S_adaptive_vol_control_proportional': ('strategies.implementations.S_adaptive_vol_control_proportional', 'AdaptiveVolControlProportional'),
    # Roman 2026: SVD condition-number MRI over 11 sector ETFs — monthly SPY timing gate
    'S_market_rank_indicator_timing': ('strategies.implementations.S_market_rank_indicator_timing', 'MarketRankIndicatorTiming'),
    # Quantpedia: Option Expiration Week Effect — long OEF Mon–Thu of 3rd-Friday expiry week
    'S_ast_option_expiration_week_effect': ('strategies.implementations.S_ast_option_expiration_week_effect', 'OptionExpirationWeekEffect'),
    # Quantpedia: Momentum in Mutual Fund Returns — quarterly top-decile 6-month momentum rotation across broad ETF proxy basket
    'S_ast_momentum_in_mutual_fund_returns': ('strategies.implementations.S_ast_momentum_in_mutual_fund_returns', 'MomentumInMutualFundReturns'),
    # Quantpedia: Momentum Factor Effect in Stocks — monthly long top-quintile / short bottom-quintile UMD portfolio (Jegadeesh & Titman)
    'S_ast_momentum_factor_effect_in_stocks': ('strategies.implementations.S_ast_momentum_factor_effect_in_stocks', 'AstMomentumFactorEffectInStocks'),
    # Quantpedia: Momentum Factor and Style Rotation Effect — monthly long winner / short loser across 6 Russell/S&P style ETFs
    'S_ast_momentum_factor_and_style_rotation_effect': ('strategies.implementations.S_ast_momentum_factor_and_style_rotation_effect', 'MomentumFactorStyleRotation'),
    # Quantpedia: Momentum Effect in Commodities — monthly long/short quintile on 252-day ROC across commodity ETF proxies
    'S_ast_momentum_effect_in_commodities': ('strategies.implementations.S_ast_momentum_effect_in_commodities', 'AstMomentumEffectInCommodities'),
    # Quantpedia: Market Sentiment and Overnight Anomaly — SPY overnight hold scaled by SPY/VIX SMA conditions
    'S_ast_market_sentiment_and_an_overnight_anomaly': ('strategies.implementations.S_ast_market_sentiment_and_an_overnight_anomaly', 'MarketSentimentOvernightAnomaly'),
    # Singha, Aguilera-Toste & Lahiri 2025: forecast-to-fill EMA trend + momentum z-score on GLD, vol-targeted Kelly
    'S_gold_trend_momentum_vol_target': ('strategies.implementations.S_gold_trend_momentum_vol_target', 'GoldTrendMomentumVolTarget'),
    # Quantpedia: Low Volatility Factor Effect in Stocks — monthly long bottom-quartile (lowest 3yr weekly vol) large-cap equities
    'S_ast_low_volatility_factor_effect_in_stocks': ('strategies.implementations.S_ast_low_volatility_factor_effect_in_stocks', 'AstLowVolatilityFactorEffectInStocks'),
    # Aarab 2025: Aligned Economic Index market timing under yield-curve state-switching
    'S_aligned_economic_index_regime_timing': ('strategies.implementations.S_aligned_economic_index_regime_timing', 'AlignedEconomicIndexRegimeTiming'),
    # Quantpedia: Asset Growth Effect — annual June long/short decile sort on YoY total-asset growth
    'S_ast_asset_growth_effect': ('strategies.implementations.S_ast_asset_growth_effect', 'AssetGrowthEffect'),
    # Quantpedia: ROA Effect Within Stocks — monthly long/short decile sort by trailing ROA within large/small-cap halves
    'S_ast_roa_effect_within_stocks': ('strategies.implementations.S_ast_roa_effect_within_stocks', 'AstROAEffectWithinStocks'),
    # Quantpedia: Accrual Anomaly (Sloan 1996) — annual May long/short decile on balance-sheet accruals
    'S_accrual_anomaly': ('strategies.implementations.S_accrual_anomaly', 'AccrualAnomaly'),
    # Quantpedia: Combining F-Score and Short-Term Reversals — monthly long past losers (F≥7) / short past winners (F≤3)
    'S_ast_combining_fundamental_fscore_and_equity_short_term_reversals': ('strategies.implementations.S_ast_combining_fundamental_fscore_and_equity_short_term_reversals', 'AstCombiningFscoreShortTermReversals'),
    # Quantpedia: Earnings Announcement Premium — long high-VCR expected announcers / short non-announcers, monthly
    'S_ast_earnings_announcement_premium': ('strategies.implementations.S_ast_earnings_announcement_premium', 'EarningsAnnouncementPremium'),
    # Quantpedia: Earnings Quality Factor — composite quality score long/short, annual rebalance end of June
    'S_ast_earnings_quality_factor': ('strategies.implementations.S_ast_earnings_quality_factor', 'EarningsQualityFactor'),
    # Quantpedia: Earnings Announcements + Buybacks — long upcoming-earnings stocks with prior insider-buy signal
    'S_ast_earnings_announcements_combined_with_stock_repurchases': ('strategies.implementations.S_ast_earnings_announcements_combined_with_stock_repurchases', 'AstEarningsAnnouncementsCombinedWithStockRepurchases'),
    # Quantpedia: Value Factor Effect Within Countries — annual December rotation into cheapest-tercile country ETFs by Shiller CAPE
    'S_ast_value_factor_effect_within_countries': ('strategies.implementations.S_ast_value_factor_effect_within_countries', 'ValueFactorEffectWithinCountries'),
    # Quantpedia: FED Model — yield-gap OLS predictor for SPY vs SHY rotation
    'S_ast_fed_model':                                               ('strategies.implementations.S_ast_fed_model',                                               'AstFedModel'),
    # Quantpedia: Momentum Factor Combined with Asset Growth Effect — monthly long/short within highest-asset-growth decile
    'S_ast_momentum_factor_combined_with_asset_growth_effect': ('strategies.implementations.S_ast_momentum_factor_combined_with_asset_growth_effect', 'MomentumFactorCombinedWithAssetGrowthEffect'),
    # Quantpedia: R&D Expenditures and Stock Returns — annual April long/short quintile on 5yr decay-weighted R&D-to-MarketCap
    'S_ast_rd_expenditures_and_stock_returns': ('strategies.implementations.S_ast_rd_expenditures_and_stock_returns', 'RDExpendituresAndStockReturns'),
    # Quantpedia: Residual Momentum Factor — OLS-orthogonalized 12-1M score long/short decile (Blitz, Huij & Martens 2011)
    'S_ast_residual_momentum_factor': ('strategies.implementations.S_ast_residual_momentum_factor', 'AstResidualMomentumFactor'),
    # Quantpedia: Value Book-to-Market Factor — long bottom-quintile P/B (value), short top-quintile P/B (growth), annual December rebalance
    'S_ast_value_book_to_market_factor': ('strategies.implementations.S_ast_value_book_to_market_factor', 'AstValueBookToMarketFactor'),
    # Chen, Hansen & Tong 2026: Split-Session Cluster GARCH — overnight/intraday EWMA blend + sector clustering → long-only GMV
    'S_split_session_cluster_garch_gmv': ('strategies.implementations.S_split_session_cluster_garch_gmv', 'SplitSessionClusterGarchGMV'),
    # Ansari, Jain & Iyer 2026: Marchenko-Pastur spectral denoising → Markov-chain coreness → LONG top-40 peripheral assets
    'S_spectral_denoising_peripheral_portfolio': ('strategies.implementations.S_spectral_denoising_peripheral_portfolio', 'SpectralDenoisingPeripheralPortfolio'),
    # Basilico 2026: dash-for-cash calendar overlay — long/short momentum quintiles in last 6 trading days of month
    'S_intramonth_momentum_cycle': ('strategies.implementations.S_intramonth_momentum_cycle', 'IntramontMomentumCycle'),
    # LeCompte, Suominen & Hjalmarsson 2026: TSMOM gated by Boundaries metric (CAPE + div-yield + term-spread extremes)
    'S_valuation_bounded_tsmom': ('strategies.implementations.S_valuation_bounded_tsmom', 'S_valuation_bounded_tsmom'),
    # Research-pipeline batch wired 2026-07-20 — impl files + manifest 'live' +
    # registry approval existed but _IMPL_MAP wiring was never done (same gap as
    # the Oxford batch above): get_approved_strategies() skipped all 10 with a
    # warning, so they produced 0 live signals while backtests (file-path loader)
    # ran fine.
    'S_52wk_low_capitulation_reversal': ('strategies.implementations.S_52wk_low_capitulation_reversal', 'FiftyTwoWeekLowCapitulationReversal'),
    'S_amihud_illiquidity_premium': ('strategies.implementations.S_amihud_illiquidity_premium', 'AmihudIlliquidityPremium'),
    'S_btc_equity_spillover': ('strategies.implementations.S_btc_equity_spillover', 'BtcEquitySpillover'),
    'S_earnings_sue_pead': ('strategies.implementations.S_earnings_sue_pead', 'EarningsSuePead'),
    'S_short_volume_settlement_predictor': ('strategies.implementations.S_short_volume_settlement_predictor', 'ShortVolumeSettlementPredictor'),
    'S_ecf_bias_corrected_liquidity_premium': ('strategies.implementations.S_ecf_bias_corrected_liquidity_premium', 'EcfBiasCorrectedLiquidityPremium'),
    'S_factor_momentum_rotation': ('strategies.implementations.S_factor_momentum_rotation', 'FactorMomentumRotation'),
    'S_9sig_tqqq_nav_rebalance': ('strategies.implementations.S_9sig_tqqq_nav_rebalance', 'Sig9TqqqNavRebalance'),
    'S_9sig_tqqq_nav_rebalance_tv2': ('strategies.implementations.S_9sig_tqqq_nav_rebalance_tv2', 'Sig9TqqqNavRebalanceTv2'),
    'S_graham_number_value_screen': ('strategies.implementations.S_graham_number_value_screen', 'GrahamNumberValueScreen'),
    'S_graham_number_value_screen_tv2': ('strategies.implementations.S_graham_number_value_screen_tv2', 'GrahamNumberValueScreenTv2'),
    'S_overnight_intraday_tug_of_war': ('strategies.implementations.S_overnight_intraday_tug_of_war', 'OvernightIntradayTugOfWar'),
    'S_return_stacking_gold_managed_futures': ('strategies.implementations.S_return_stacking_gold_managed_futures', 'ReturnStackingGoldManagedFutures'),
    'S_return_stacking_gold_managed_futures_tv2': ('strategies.implementations.S_return_stacking_gold_managed_futures_tv2', 'ReturnStackingGoldManagedFuturesTv2'),
    'S_rachev_ratio_etf_scenario_opt': ('strategies.implementations.S_rachev_ratio_etf_scenario_opt', 'RachevRatioEtfScenarioOpt'),
    'S_rachev_ratio_etf_scenario_opt_tv2': ('strategies.implementations.S_rachev_ratio_etf_scenario_opt_tv2', 'RachevRatioEtfScenarioOptTv2'),
    'S_garch_copula_cvar_scenario': ('strategies.implementations.S_garch_copula_cvar_scenario', 'GarchCopulaCvarScenario'),
    'S_garch_copula_cvar_scenario_tv2': ('strategies.implementations.S_garch_copula_cvar_scenario_tv2', 'GarchCopulaCvarScenarioTv2'),
    'S_cvar_minvar_etf_diversification': ('strategies.implementations.S_cvar_minvar_etf_diversification', 'CvarMinVarEtfDiversification'),
    'S_cvar_minvar_etf_diversification_tv2': ('strategies.implementations.S_cvar_minvar_etf_diversification_tv2', 'CvarMinVarEtfDiversificationTv2'),
    'S_pre_earnings_vol_runup': ('strategies.implementations.S_pre_earnings_vol_runup', 'PreEarningsVolRunup'),
    'S_amortized_neural_filter_stat_arb': ('strategies.implementations.S_amortized_neural_filter_stat_arb', 'AmortizedNeuralFilterStatArb'),
    'S_amortized_neural_filter_stat_arb_tv2': ('strategies.implementations.S_amortized_neural_filter_stat_arb_tv2', 'AmortizedNeuralFilterStatArbTv2'),
    'S_leveraged_portfolio_trend_brake': ('strategies.implementations.S_leveraged_portfolio_trend_brake', 'LeveragedPortfolioTrendBrake'),
    'S_leveraged_portfolio_trend_brake_tv2': ('strategies.implementations.S_leveraged_portfolio_trend_brake_tv2', 'LeveragedPortfolioTrendBrakeTv2'),
    'S_regime_age_momentum': ('strategies.implementations.S_regime_age_momentum', 'RegimeAgeMomentum'),
    'S_volume_shock_overnight_drift': ('strategies.implementations.S_volume_shock_overnight_drift', 'VolumeShockOvernightDrift'),
    'S_vwap_closing_pressure': ('strategies.implementations.S_vwap_closing_pressure', 'VwapClosingPressure'),
    # Moskowitz, Ooi & Pedersen 2012: vol-scaled long-short TSMOM across cross-asset ETPs
    'S_tsmom_cross_asset_vol_scaled': ('strategies.implementations.S_tsmom_cross_asset_vol_scaled', 'TSMOMCrossAssetVolScaled'),
    # Sepp & Lucic 2026: EWMA on vol-normalized returns captures spectral trend alpha at low frequencies
    'S_spectral_trend_ewma_vol_target': ('strategies.implementations.S_spectral_trend_ewma_vol_target', 'SpectralTrendEWMAVolTarget'),
    # Research batch wired 2026-07-27 — impl files + manifest 'live' + registry approval existed
    # but _IMPL_MAP wiring was missing; fallback discovery loaded them but without explicit wiring.
    'S_downside_beta_premium': ('strategies.implementations.S_downside_beta_premium', 'DownsideBetaPremium'),
    'S_insider_drawdown_confirmation': ('strategies.implementations.S_insider_drawdown_confirmation', 'InsiderDrawdownConfirmation'),
    # Ravagnani et al. 2026: AR forecast-error uncertainty robust hedge ratio (ETP pairs)
    'S_robust_min_variance_hedge': ('strategies.implementations.S_robust_min_variance_hedge', 'RobustMinVarHedge'),
    # Benhamou/Ohana/Guez/Setrouk/Saadi/Jacquot 2026 arXiv:2611.03453: penalize a cross-asset
    # ETF momentum book's projection onto the panel's leading eigenportfolio (crowded common trade)
    'S_eigenportfolio_collision_penalty': ('strategies.implementations.S_eigenportfolio_collision_penalty', 'EigenportfolioCollisionPenalty'),
    # Benhamou/Ohana/Guez/Setrouk/Saadi/Jacquot 2026 arXiv:2611.03453, variant 2 of 2: continuous
    # 21d cross-sectional reversal book, tolled per-asset by squared loading on the panel's leading
    # eigenportfolio (covariance-based, 156w window), weekly rebalance
    'S_eigenportfolio_collision_penalty_tv2': ('strategies.implementations.S_eigenportfolio_collision_penalty_tv2', 'EigenportfolioCollisionPenaltyTv2'),
    # Varner 2026 arXiv:2611.03022: bounded trend/beta/market-direction preference score
    # selects + weights a long-only equity book; monthly horizon / GBM forecast-band
    # breach / basket drawdown stop rebalance trigger, whichever fires first
    'S_mpc_score_rebalanced_equity': ('strategies.implementations.S_mpc_score_rebalanced_equity', 'MpcScoreRebalancedEquity'),
    # Varner 2026 arXiv:2611.03022, variant 2 of 2: 12-1 momentum + full-year beta (soft-capped,
    # not hard-excluded) + quarterly market-direction preference score; equal-weights a score-
    # quantile selection; quarterly horizon / GBM forecast-band breach on the market index /
    # basket drawdown stop rebalance trigger, whichever fires first
    'S_mpc_score_rebalanced_equity_tv2': ('strategies.implementations.S_mpc_score_rebalanced_equity_tv2', 'MpcScoreRebalancedEquityTv2'),
    # Keim & Stambaugh 1984: Weekend effect — Monday equity returns systematically negative
    'S_weekend_effect_monday_short': ('strategies.implementations.S_weekend_effect_monday_short', 'WeekendEffectMondayShort'),
    # Singha et al. 2026 substack: 20-day Donchian breakout + EMA trend filter on GLD, Chandelier stop
    'S_gold_donchian_breakout_ema_filter': ('strategies.implementations.S_gold_donchian_breakout_ema_filter', 'GoldDonchianBreakoutEmaFilter'),
    # Ryan 2026: conformal prediction intervals as the scale in fractional Kelly sizing across 8 ETFs
    'S_conformal_kelly_etp_sizing': ('strategies.implementations.S_conformal_kelly_etp_sizing', 'ConformalKellyEtpSizing'),
    # Feinstein/Florescu/O'Leary 2026: G3M-invariant band-rebalancing of an equal-weight target-weight mandate
    'S_g3m_band_rebalancing_target_weight': ('strategies.implementations.S_g3m_band_rebalancing_target_weight', 'G3mBandRebalancingTargetWeight'),
    # Johnson 2026: RSI(3)<10 oversold bounce on top-half ATRP(63) Nasdaq 100 names, 1.75% profit target
    'S_nasdaq100_rsi3_mean_reversion': ('strategies.implementations.S_nasdaq100_rsi3_mean_reversion', 'Nasdaq100Rsi3MeanReversion'),
    # Trading & Investing Strategies 2026: 2-day consecutive pullback > 1 ATR + 200-SMA uptrend on SPY/QQQ
    'S_two_day_pullback_atr_uptrend': ('strategies.implementations.S_two_day_pullback_atr_uptrend', 'TwoDayPullbackAtrUptrend'),
    # kruegeralgorithms.com 2026: >=1x ATR(14) down-day fade (LONG next session) on SPY/QQQ/DIA; up-days no-signal (falsification study)
    'S_day_after_big_move_contrarian_fade': ('strategies.implementations.S_day_after_big_move_contrarian_fade', 'DayAfterBigMoveContrarianFade'),
    # kruegeralgorithms.com 2026: confirmed close-through breakout of a 5-bar fractal swing + retest of the pre-breakout order block, FVG confluence (falsification study — 3308 ICT/SMC rule variants, no edge survives multiple-testing correction)
    'S_ict_smart_money_concepts': ('strategies.implementations.S_ict_smart_money_concepts', 'IctSmartMoneyConceptsTV2'),
    # kruegeralgorithms.com 2026: open vs EMA(12) of prior closes -> LONG/SHORT, broad equity universe (falsification study — viral +982% rule is leverage + bull drift, no detectable lead over always-long) (variant 1 of 2)
    'S_first_candle_ema12_breakout': ('strategies.implementations.S_first_candle_ema12_breakout', 'FirstCandleEma12Breakout'),
    # kruegeralgorithms.com 2026: 200-day SMA event-trigger trend filter on IAU (gold) (falsification study — trend profits are long-beta exposure, long gold ~91% of the time vs buy-and-hold) (variant 1 of 2)
    'S_gold_trend_long_beta': ('strategies.implementations.S_gold_trend_long_beta', 'GoldTrendLongBeta'),
    # arXiv 2610.11917 (Yadav & Mehra, 2026): robust mean / worst-case tau=0.10-expectile score (L1-Wasserstein-dilated by 0.5x MAD), top-5% long-only equal-weight sleeve (variant 1 of 2)
    'S_expectile_wasserstein_robust_portfolio': ('strategies.implementations.S_expectile_wasserstein_robust_portfolio', 'ExpectileWassersteinRobustPortfolio'),
    # arXiv 2610.29652 (Gao, Li, Wang, Zhang, 2026): standardized worst-case-ES score (Gaussian reference, per-ticker KL radius from realized-vol CV), top-quintile long-only weight-tilted sleeve, weekly rebalance (variant 1 of 2)
    'S_worst_case_es_robust_portfolio': ('strategies.implementations.S_worst_case_es_robust_portfolio', 'WorstCaseEsRobustPortfolio'),
    # arXiv 2610.29652 (Gao, Li, Wang, Zhang, 2026): standardized worst-case-ES score (EWMA Gaussian reference, single global KL radius), market-neutral long/short decile sleeve, monthly rebalance (variant 2 of 2)
    'S_worst_case_es_robust_portfolio_tv2': ('strategies.implementations.S_worst_case_es_robust_portfolio_tv2', 'WorstCaseEsRobustPortfolioTv2'),
    # Trading & Investing Strategies 2025: 3 consecutive bearish candles (close<open) on SPY → mean-reversion long
    'S_spy_three_down_days_mean_reversion': ('strategies.implementations.S_spy_three_down_days_mean_reversion', 'SpyThreeDownDaysMeanReversion'),
    # QuantSeeker 2026: first 30-minute SPY/QQQ return predicts last 30-minute return → LONG at 15:30 ET
    'S_intraday_first_half_hour_momentum_etf': ('strategies.implementations.S_intraday_first_half_hour_momentum_etf', 'IntradayFirstHalfHourMomentumEtf'),
    # Chehab et al. 2026: MINGLE — jointly learned factor exposures + exposure-similarity graph Laplacian min-var
    'S_mingle_factor_graph_portfolio': ('strategies.implementations.S_mingle_factor_graph_portfolio', 'MingleFactorGraphPortfolio'),
    # Döbelt 2026: sector-aware LSTM — 60-day reversal + sector-quintile momentum predicts cross-sectional outperformance
    'S_lstm_sector_embedding_reversal_momentum': ('strategies.implementations.S_lstm_sector_embedding_reversal_momentum', 'LSTMSectorEmbeddingReversalMomentum'),
    # Döbelt 2026: sector-aware LSTM proxy — reversal + 12m industry momentum, SP500 universe
    'S_lstm_sector_embedding_sp500': ('strategies.implementations.S_lstm_sector_embedding_sp500', 'LSTMSectorEmbeddingSP500'),
    # QuantSeeker 2026: HAR-RV + VIX timing composite predicts S&P 500 drawdowns → LONG/FLAT SPY
    'S_vol_indicators_sp500_drawdown_timing': ('strategies.implementations.S_vol_indicators_sp500_drawdown_timing', 'VolIndicatorsSP500DrawdownTiming'),
    # Molnar 2026: halving-clock cycle timing — calendar LONG/FLAT on BTC-USD (top-cluster p~5e-6)
    'S_btc_halving_clock_cycle_timing': ('strategies.implementations.S_btc_halving_clock_cycle_timing', 'BtcHalvingClockCycleTiming'),
    # Choi 2026: minimum-EVaR long-only monthly rotation across 11 US sector SPDR ETFs
    'S_evar_tempered_stable_sector_etf': ('strategies.implementations.S_evar_tempered_stable_sector_etf', 'EvarTemperedStableSectorEtf'),
    # Varadi / Allocate Smartly 2026: monthly growth x inflation macro-quadrant sector rotation (XLE/XLK/XLU/IEF)
    'S_inflation_compass_sector_rotation': ('strategies.implementations.S_inflation_compass_sector_rotation', 'InflationCompassSectorRotation'),
    # Beta sleeve: long SPY every bar, hold 21; sized on the market regime Sharpe (spec §2.4)
    'S_beta_spy': ('strategies.implementations.S_beta_spy', 'BetaSpy'),
    # Crypto beta sleeve: long BTC-USD every bar, hold 21; sized on the crypto-regime S_m (crypto engine Phase 3)
    'S_beta_btc': ('strategies.implementations.S_beta_btc', 'BetaBtc'),
    # Jakub 2026: monthly-refresh Granger-causal lead-lag pairs, LONG/SHORT the follower in the leader's prior-move direction
    'S_lead_lag_granger_causality': ('strategies.implementations.S_lead_lag_granger_causality', 'LeadLagGrangerCausality'),
    # Jakub 2026 (variant 2): weekly-refresh Granger-causal lead-lag pairs on low-vol candidates, full 2yr estimation window
    'S_lead_lag_granger_causality_v2': ('strategies.implementations.S_lead_lag_granger_causality_v2', 'LeadLagGrangerCausalityV2'),
    # Deng/Zhang 2026: MiniRocket-KMeans lead-lag clustering, monthly refresh, LONG/SHORT followers on cluster leader's prior return (variant 1 of 2)
    'S_leadlag_cluster_minirocket': ('strategies.implementations.S_leadlag_cluster_minirocket', 'LeadLagClusterMinirocket'),
    # Deng/Zhang 2026 (variant 2): liquidity-prefiltered MiniRocket-KMeans clusters, weekly refresh, multi-lag out-strength centrality leader
    'S_leadlag_cluster_minirocket_v2': ('strategies.implementations.S_leadlag_cluster_minirocket_v2', 'LeadLagClusterMinirocketV2'),
    # PyQuant News 2026: inverse-volatility risk parity — LONG-only equal-risk-contribution allocation, monthly rebalance
    'S_inverse_volatility_risk_parity': ('strategies.implementations.S_inverse_volatility_risk_parity', 'InverseVolatilityRiskParity'),
    # Gasparavicius/Grigutis 2026: diagonal-Q generalized-Markowitz tangency score, cross-sectional LONG/SHORT decile, monthly rebalance
    'S_quadratic_risk_tangency_mvo': ('strategies.implementations.S_quadratic_risk_tangency_mvo', 'QuadraticRiskTangencyMVO'),
    # Guo/Wang/Zhang 2026: Ito signature-conditioned VRP harvesting on SPY options, delta-hedged strangle, sized by path-order signature term
    'S_ito_signature_vol_hedge': ('strategies.implementations.S_ito_signature_vol_hedge', 'ItoSignatureVolHedge'),
    # Jiang/Tian 2005 (RFS): model-free implied variance (MFIV) minus trailing realized vol on SPY options, delta-hedged straddle
    'S_model_free_iv_forecast': ('strategies.implementations.S_model_free_iv_forecast', 'ModelFreeIvForecast'),
    # Shiraya/Yamakami/Yamazaki 2026: volatility-scaled SDF from SPY options (RN skew/tail-adjusted Martin bound) forecasts the forward SPY equity premium, LONG/SHORT
    'S_option_sdf_equity_premium': ('strategies.implementations.S_option_sdf_equity_premium', 'OptionSdfEquityPremium'),
    # Li/Wang 2026: Cremers-Weinbaum IV spread + Bakshi et al. skew proxy, cross-sectional rank, regime-partitioned
    'S_iv_spread_skew_regime_dependent': ('strategies.implementations.S_iv_spread_skew_regime_dependent', 'IVSpreadSkewRegimeDependent'),
    # Walter/Zimmer/Ulrich 2026: option-implied jump-tail/kurtosis/convexity proxies orthogonalized vs momentum+vol via OLS, cross-sectional LONG/SHORT decile, monthly rebalance
    'S_option_implied_tail_premium': ('strategies.implementations.S_option_implied_tail_premium', 'OptionImpliedTailPremium'),
    # Gatheral/Jacquier 2013: arbitrage-free SVI wing-vs-ATM surface_premium mean reversion on SPY options, delta-hedged strangle, skew secondary conviction
    'S_svi_vol_surface_relative_value': ('strategies.implementations.S_svi_vol_surface_relative_value', 'SviVolSurfaceRelativeValue'),
    # Luo/Lin/Luo/Minh/Zhang/Liu 2026: additive-martingale no-arb surface fair value (mfiv_30d) vs quoted iv30 mean reversion on SPY options, delta-hedged strangle, fitted-tail richness secondary conviction
    'S_iv_surface_no_arb_relative_value': ('strategies.implementations.S_iv_surface_no_arb_relative_value', 'IvSurfaceNoArbRelativeValue'),
    # Wang/Slepaczuk/Sakowski 2026: deterministic proxy for an oracle-guided MLP+RL exit policy (time-to-expiry, PnL proxy, realized/implied vol gap) on SPY-proxy SPX short ATM straddles
    'S_spx_straddle_rl_exit_timing': ('strategies.implementations.S_spx_straddle_rl_exit_timing', 'SpxStraddleRlExitTiming'),
    # quantish 2025: SPX first-60-min opening range sets bias; confirmed 10:30-noon breakout -> sell $15-wide 0DTE credit spread at the range extreme, SPY chain proxy
    'S_spx_0dte_opening_range_breakout': ('strategies.implementations.S_spx_0dte_opening_range_breakout', 'SpxZeroDteOpeningRangeBreakout'),
    # Ebadollahyvahed/Umeorah 2026: weekend BTC/ETH/XRP realized-variance common factor forecasts Monday equity variance (post-2024 break) -> BUY_VOL SPY ATM straddle on an elevated z-score
    'S_weekend_crypto_vol_monday_premium': ('strategies.implementations.S_weekend_crypto_vol_monday_premium', 'WeekendCryptoVolMondayPremium'),
    # Wysocki 2026: LTR proxy ranking 8 delta-targeted SPXW 0DTE short puts + SKIP via a regime/tail-risk-aware expected-value score, SPY chain proxy
    'S_spxw_0dte_ltr_put_ranker': ('strategies.implementations.S_spxw_0dte_ltr_put_ranker', 'SpxwZeroDteLtrPutRanker'),
    # therefutation.com 2026: golden/death cross (SMA50 x SMA200) event-triggered trend signal, OOS negative-result replication, all-regime coverage
    'S_golden_cross_trend_signal': ('strategies.implementations.S_golden_cross_trend_signal', 'GoldenCrossTrendSignal'),
    # crackingmarkets.com 2025: 3-day -6% dip + above-200SMA uptrend filter, short-horizon LONG-only bounce (variant 1 of 2)
    'S_short_term_dip_reversion': ('strategies.implementations.S_short_term_dip_reversion', 'ShortTermDipReversion'),
    # Vera-Marun 2026: power-law growth + vol-decay (gamma~1/2) imply near time-invariant Kelly-optimal BTC-USD allocation (variant 1 of 2)
    'S_btc_kelly_powerlaw_vol_decay': ('strategies.implementations.S_btc_kelly_powerlaw_vol_decay', 'BtcKellyPowerlawVolDecay'),
    # Hsieh 2026: robust drawdown invariance + closed-form Bellman-optimal exposure policy, convex cushion ramp on SPY (variant 1 of 2)
    'S_drawdown_cushion_exposure_control': ('strategies.implementations.S_drawdown_cushion_exposure_control', 'DrawdownCushionExposureControl'),
    # Cotton 2026: NCO/global-MV Schur bridge, gamma-damped cross-cluster complement, closed-form gamma* (variant 1 of 2)
    'S_nco_schur_bridge_minvar': ('strategies.implementations.S_nco_schur_bridge_minvar', 'NcoSchurBridgeMinVar'),
    # Melchor Alaiz 2026: fixed-delta constant-correlation shrinkage, long-only global min-variance (variant 1 of 2)
    'S_covariance_shrinkage_minvar': ('strategies.implementations.S_covariance_shrinkage_minvar', 'CovarianceShrinkageMinVar'),
    # Chen 2026: long-only min-variance re-solved under an explicit effective-breadth floor (N_eff >= 25% of universe), calibrated by bisecting a ridge-shrinkage intensity instead of a Wasserstein penalty (variant 1 of 2)
    'S_wasserstein_breadth_minvar': ('strategies.implementations.S_wasserstein_breadth_minvar', 'WassersteinBreadthMinVar'),
    # Chen 2026: long-only min-variance re-solved under an explicit effective-breadth floor (N_eff >= 1.25x the correlation matrix's participation ratio), enforced by power-tempering the min-variance solution; monthly rebalance, stress-regime-only (variant 2 of 2)
    'S_wasserstein_breadth_minvar_tv2': ('strategies.implementations.S_wasserstein_breadth_minvar_tv2', 'WassersteinBreadthMinVarTv2'),
    # quantt.co.uk 2026: ADF (p<0.05) + Hurst<0.5 (R/S on returns) + finite OU half-life (3-60d) triple test, zscore vs rolling log-mean sized to half-life (variant 1 of 2)
    'S_adf_hurst_half_life_mean_reversion': ('strategies.implementations.S_adf_hurst_half_life_mean_reversion', 'AdfHurstHalfLifeMeanReversion'),
    # Melchor Alaiz 2026 (hmaquant.substack.com): per-ticker dealer GEX sign (options_eod OI x gamma) gates momentum (GEX<0) vs mean-reversion (GEX>=0) on the daily close-to-close return
    'S_dealer_gamma_exposure_flow': ('strategies.implementations.S_dealer_gamma_exposure_flow', 'DealerGammaExposureFlow'),
    # An/Kim 2026 (arXiv:2610.04348): price-weight (not cap-weight) diversity portfolio, p=0.5, split-jump names excluded rather than wealth-corrected
    'S_diversity_weighted_price_generated': ('strategies.implementations.S_diversity_weighted_price_generated', 'DiversityWeightedPriceGenerated'),
    # Krüger 2026 (kruegeralgorithms.com): VIX9D>VIX / VIX>VIX3M curve inversion, elevated VVIX, or short dealer gamma (>=2 of the available flags) predicts next-session range expansion on SPY ATM straddles
    'S_vix_gamma_range_width': ('strategies.implementations.S_vix_gamma_range_width', 'VixGammaRangeWidth'),
    # Lewis 2026 (arXiv:2610.22144): OAS shrinkage intensity corrected by cross-sectional excess kurtosis (heavy tails), long-short global min-variance weights (variant 1 of 2)
    'S_oas_extended_covariance_shrinkage': ('strategies.implementations.S_oas_extended_covariance_shrinkage', 'OasExtendedCovarianceShrinkage'),
    # C7 DSL pilots (candidates): SIGNAL-formula twins of golden-cross tv2 / Amihud / Oxford Bollinger
    'S_golden_cross_trend_signal_tv2_dsl': ('strategies.implementations.S_golden_cross_trend_signal_tv2_dsl', 'GoldenCrossTrendStateTV2Dsl'),
    'S_amihud_illiquidity_premium_dsl': ('strategies.implementations.S_amihud_illiquidity_premium_dsl', 'AmihudIlliquidityPremiumDsl'),
    'oxf_bollinger_momentum_dsl': ('strategies.implementations.oxf_bollinger_momentum_dsl', 'OxfBollingerMomentumDsl'),
    'S_gem_dual_momentum_rotation': ('strategies.implementations.S_gem_dual_momentum_rotation', 'GemDualMomentumRotation'),
    'S_sector_fund_annual_momentum_rotation': ('strategies.implementations.S_sector_fund_annual_momentum_rotation', 'SectorFundAnnualMomentumRotation'),
    # yuratrading.com (2026): RSI(2) pullback mean-reversion on gold — source paper falsifies the hourly-bar
    # version net of real tick costs; daily-bar GLD adaptation (variant 1 of 2, forced by data availability)
    'S_rsi2_hourly_gold_meanrev': ('strategies.implementations.S_rsi2_hourly_gold_meanrev', 'Rsi2HourlyGoldMeanrev'),
    # same source, variant 2 of 2: no trend filter + classic Connors(10/70) thresholds + 20-day time
    # stop + a more punishing 12bps round-trip cost assumption
    'S_rsi2_hourly_gold_meanrev_tv2': ('strategies.implementations.S_rsi2_hourly_gold_meanrev_tv2', 'Rsi2HourlyGoldMeanrevTv2'),
    # yuratrading.com (2026): falsification of multi-market trend diversification at retail
    # scale (6 markets: SPY/TLT/GLD/USO/UUP/EEM); variant 1 of 2 (126d lookback, inverse-vol
    # risk-parity sizing, monthly rebalance)
    'S_retail_scale_multimarket_trend': ('strategies.implementations.S_retail_scale_multimarket_trend', 'RetailScaleMultimarketTrend'),
    # yuratrading.com (2026): falsification of multi-market trend diversification at retail
    # scale (6 markets: SPY/IEF/GLD/DBC/FXE/VNQ); variant 2 of 2 (252d lookback, literal
    # Kelly mu/sigma^2 sizing, weekly rebalance, explicit FLAT)
    'S_retail_scale_multimarket_trend_tv2': ('strategies.implementations.S_retail_scale_multimarket_trend_tv2', 'RetailScaleMultimarketTrendTv2'),
    # Dong/Ge/Li/Su 2026 (arXiv 2611.03391) S-LASSO characteristics pricing, variant 2 of 2:
    # Lasso group-selection (hard drop) + unpenalized OLS refit on surviving design;
    # 1m reversal / 12-1 momentum / size^3 / vol-size & momentum-leverage interactions;
    # quarterly refit, rank-based confidence tiers
    'S_characteristics_lasso_pricing_tv2': ('strategies.implementations.S_characteristics_lasso_pricing_tv2', 'CharacteristicsLassoPricingTv2'),
    # do Nascimento de Freitas et al. 2026 (arXiv 2611.06919) B3 quality/value + SMA(9/46)
    # crossover hybrid; variant 1 of 2: balance-sheet P/BV route, working_capital/total_assets
    # liquidity proxy for Current Ratio, rank-based composite, top-quintile screen, literal
    # crossover events (not a held-state test)
    'S_br_quality_value_sma_crossover': ('strategies.implementations.S_br_quality_value_sma_crossover', 'BrQualityValueSmaCrossover'),
    # do Nascimento de Freitas et al. 2026 (arXiv 2611.06919), variant 2 of 2: income-implied
    # P/BV route (book_equity = net_income/roe), assets/liabilities solvency proxy for Current
    # Ratio, z-score composite, median-split screen, continuously-held SMA state test
    # (force-flattens on screen dropout), monthly rebalance of the full rule
    'S_br_quality_value_sma_crossover_tv2': ('strategies.implementations.S_br_quality_value_sma_crossover_tv2', 'BrQualityValueSmaCrossoverTv2'),
    # Chan & Chu 2026 (arXiv 2611.10333), variant 1 of 2: 5-estimator hedge-ratio ensemble
    # (min-var, robust/LAD-proxy, downside-semivariance, 20% tail, 5% ES-tail beta) used as
    # a cross-estimator-agreement confidence gate, then low/high ensemble-beta anomaly LONG/SHORT
    'S_adaptive_hedge_ratio_ensemble': ('strategies.implementations.S_adaptive_hedge_ratio_ensemble', 'AdaptiveHedgeRatioEnsemble'),
    # Chan & Chu 2026 (arXiv 2611.10333), variant 2 of 2: tail-conditional (20% / 5% ES) betas
    # minus unconditional minimum-variance beta = crash-beta divergence factor, weekly rebalance
    'S_adaptive_hedge_ratio_ensemble_tv2': ('strategies.implementations.S_adaptive_hedge_ratio_ensemble_tv2', 'AdaptiveHedgeRatioEnsembleTv2'),
    # Askar 2026 (aligrithm.com), variant 1 of 2: fixed cross-sector equity panel, 60d rolling
    # correlation eigen-decomposition, effective_rank/n ratio + literal all-assets sign-uniform
    # PC1 gate -> cut (FLAT) or hold (LONG SPY) overall equity gross exposure
    'S_effective_rank_diversification_collapse': ('strategies.implementations.S_effective_rank_diversification_collapse', 'EffectiveRankDiversificationCollapse'),
    # Askar 2026 (aligrithm.com), variant 2 of 2: live-universe panel, 252d rolling
    # correlation eigen-decomposition, absolute effective-rank floor + 90% majority-sign
    # PC1 gate -> active SHORT (collapse) / LONG (no collapse) SPY hedge overlay
    'S_effective_rank_diversification_collapse_tv2': ('strategies.implementations.S_effective_rank_diversification_collapse_tv2', 'EffectiveRankDiversificationCollapseTv2'),
}


def _discover_impl(strategy_id: str):
    """Fallback loader: import strategies.implementations.<strategy_id> and
    return its single BaseStrategy subclass. The research finisher writes impl
    files + manifest entries but has twice (2026-06-19 Oxford batch, 2026-07-20
    research batch) shipped live strategies without an _IMPL_MAP entry — this
    keeps those loadable instead of silently generating zero signals. Returns
    None unless exactly one concrete subclass is defined in the module itself."""
    from strategies.base import BaseStrategy
    module_path = f'strategies.implementations.{strategy_id}'
    try:
        mod = importlib.import_module(module_path)
    except Exception as e:
        logger.error(f"Fallback import failed for {strategy_id}: {e}")
        return None
    candidates = [obj for obj in vars(mod).values()
                  if isinstance(obj, type)
                  and issubclass(obj, BaseStrategy)
                  and obj is not BaseStrategy
                  and obj.__module__ == module_path]
    if len(candidates) != 1:
        logger.error(f"Fallback for {strategy_id}: expected exactly 1 BaseStrategy "
                     f"subclass in {module_path}, found {len(candidates)}")
        return None
    return candidates[0]


def load_strategy_class(strategy_id: str):
    """Import and return the class for a given strategy_id. Returns None on failure."""
    if strategy_id not in _IMPL_MAP:
        cls = _discover_impl(strategy_id)
        if cls is not None:
            logger.warning(f"strategy_id={strategy_id} not in _IMPL_MAP — loaded "
                           f"{cls.__name__} via fallback discovery; add an _IMPL_MAP entry")
            return cls
        logger.warning(f"No implementation registered for strategy_id={strategy_id}")
        return None

    module_path, class_name = _IMPL_MAP[strategy_id]
    try:
        mod = importlib.import_module(module_path)
        cls = getattr(mod, class_name)
        return cls
    except Exception as e:
        logger.error(f"Failed to load {strategy_id}: {e}")
        return None


def get_approved_strategies(db_rows: List[dict], cur=None) -> List:
    """
    Given a list of strategy_registry rows from Postgres (dicts), return
    instantiated strategy objects for those that are approved and have an
    implementation registered.

    db_rows expected fields: id, parameters (dict), status

    cur (optional): when given, the tuned-parameter rows (mig 175,
    strategies.tuned_params) are merged over the registry parameters with ONE
    query; a lookup failure logs once and keeps the registry parameters.
    """
    tuned = {}
    if cur is not None:
        ids = [r.get('id') for r in db_rows if r.get('status', '') == 'approved']
        if ids:
            try:
                from strategies import tuned_params
                tuned = tuned_params.load_many(cur, ids) or {}
            except Exception as e:
                logger.error(f'TUNED_PARAMS_LOOKUP_FAILED: tuned params lookup failed '
                             f'({type(e).__name__}: {e}); using registry/default parameters')
                tuned = {}
    instances = []
    for row in db_rows:
        sid    = row.get('id')
        status = row.get('status', '')
        if status != 'approved':
            continue

        cls = load_strategy_class(sid)
        if cls is None:
            continue

        params = row.get('parameters') or {}
        if tuned.get(sid):
            params = {**params, **tuned[sid]}
            logger.info(f"{sid}: tuned parameters applied {sorted(tuned[sid])}")
        try:
            instance = cls(parameters=params)
            # Override id with the DB row id so signals are written with the correct FK key
            instance.id = sid
            instances.append(instance)
            logger.info(f"Loaded strategy: {sid}")
        except Exception as e:
            logger.error(f"Failed to instantiate {sid}: {e}")

    return instances


def list_registered_ids() -> List[str]:
    """Return all strategy IDs with registered implementations."""
    return list(_IMPL_MAP.keys())


def validate_all() -> Dict[str, bool]:
    """Try importing all registered implementations. Returns {id: ok}."""
    results = {}
    for sid in _IMPL_MAP:
        cls = load_strategy_class(sid)
        results[sid] = cls is not None
    return results

def list_all_strategy_ids() -> list:
    """Return all registered strategy IDs."""
    return list(_IMPL_MAP.keys())
