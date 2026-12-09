"""Importing this package side-effect-imports every check module, which
registers their @check-decorated functions in the registry. New domains:
add a new module here and import it from this file."""
from . import pipeline    # noqa: F401
from . import broker      # noqa: F401
from . import regime      # noqa: F401
from . import strategies  # noqa: F401
from . import agents      # noqa: F401
from . import storage     # noqa: F401
from . import universe    # noqa: F401
from . import maintenance # noqa: F401
from . import universe_resolution          # noqa: F401
from . import universe_shadow_parity       # noqa: F401
from . import metadata_snapshot_freshness  # noqa: F401
from . import backfill_progress            # noqa: F401
from . import ticker_metadata_history_depth  # noqa: F401
from . import universe_recs_health           # noqa: F401
from . import papermint_predicate_coverage   # noqa: F401
from . import option_routing                 # noqa: F401
from . import option_hedge                   # noqa: F401
from . import index_integrity  # noqa: F401
from . import universe_tier_coherence  # noqa: F401
from . import research_processing_stuck  # noqa: F401
from . import options_eligibility_freshness  # noqa: F401
from . import fmp_profile_freshness  # noqa: F401
from . import fmp_provider_health  # noqa: F401
from . import options_aux_freshness  # noqa: F401
from . import master_freshness  # noqa: F401
from . import acting_ingest_coverage  # noqa: F401
from . import macro_events_freshness  # noqa: F401
from . import parquet_layout  # noqa: F401
from . import backtest_trades_primary  # noqa: F401
from . import scheduled_jobs  # noqa: F401
from . import crypto_breaker  # noqa: F401
from . import activation_bench  # noqa: F401
from . import mc_verdict_coverage  # noqa: F401
from . import mc_exit_search_coverage  # noqa: F401
from . import tuned_params_consistency  # noqa: F401
