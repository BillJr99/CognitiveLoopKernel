# Configuration reference

Every key `.clk/config/clk.config.json` accepts, with its default. Unknown keys
are ignored. A key left out behaves as written here.

## Top level

| Key | Default |
| --- | --- |
| `auto_commit` | `True` |
| `default_provider` | `'shell'` |
| `default_workflow` | `'engineering'` |
| `dry_run` | `False` |
| `max_iterations` | `100` |
| `project_name` | `None` |
| `provider_no_output_timeout_s` | `0` |
| `provider_timeout_s` | `0` |
| `version` | `1` |

## provider_retry

| Key | Default |
| --- | --- |
| `provider_retry.backoff_s` | `5` |
| `provider_retry.max_retries` | `10` |
| `provider_retry.stage_backoff_s` | `30` |
| `provider_retry.stage_max_retries` | `10` |

## supervise

| Key | Default |
| --- | --- |
| `supervise.max_consecutive_no_progress` | `8` |
| `supervise.max_cycles` | `100` |
| `supervise.stall_rescue` | `True` |

## recovery

| Key | Default |
| --- | --- |
| `recovery.dispatch_on_unmet_outputs` | `True` |
| `recovery.max_per_stage` | `3` |

## meta_prompt

| Key | Default |
| --- | --- |
| `meta_prompt.dispatch` | `'always'` |
| `meta_prompt.role` | `'on'` |

## consensus

| Key | Default |
| --- | --- |
| `consensus.max_parallel` | `4` |
| `consensus.max_samples` | `6` |

## validation

| Key | Default |
| --- | --- |
| `validation.auto_derive` | `True` |
| `validation.derived_command` | `None` |
| `validation.max_files_per_batch` | `25` |
| `validation.rollback_on_failure` | `'careful'` |
| `validation.warn_files_per_batch` | `5` |

## casting

| Key | Default |
| --- | --- |
| `casting.auto_cast_on_idea` | `True` |
| `casting.max_dynamic_roles` | `12` |

## robustness

| Key | Default |
| --- | --- |
| `robustness.auto_consensus` | `'on_careful'` |
| `robustness.auto_refine` | `'all'` |
| `robustness.debate` | `'careful_only'` |
| `robustness.debate_lenses` | `['correctness', 'security', 'simplicity']` |
| `robustness.debate_max_rounds` | `2` |
| `robustness.max_delegate_depth` | `1` |
| `robustness.max_qa_depth` | `6` |
| `robustness.max_quality_retries` | `4` |
| `robustness.min_response_chars` | `40` |
| `robustness.plateau_action` | `'escalate_then_reframe'` |
| `robustness.plateau_window` | `15` |
| `robustness.qa_parallel_judges` | `1` |
| `robustness.refine_accept_threshold` | `0.8` |
| `robustness.refine_max_rounds` | `10` |

## mission

| Key | Default |
| --- | --- |
| `mission.auto_consensus_on_stall` | `True` |
| `mission.charter_first` | `True` |
| `mission.commit_granularity` | `'batch'` |
| `mission.commit_trace` | `True` |
| `mission.default_phases` | `['discovery', 'product', 'engineering', 'validation', 'deployment']` |
| `mission.max_iterations_per_phase` | `3` |
| `mission.max_phases` | `12` |
| `mission.max_total_cycles` | `60` |
| `mission.min_cycles_before_done` | `1` |
| `mission.on_budget_exhausted` | `'advance'` |
| `mission.phase_gate` | `True` |
| `mission.refine_required` | `True` |
| `mission.telemetry_stdout` | `True` |

## deliberation

| Key | Default |
| --- | --- |
| `deliberation.enabled` | `True` |
| `deliberation.encourage_questions` | `True` |
| `deliberation.min_debate_rounds` | `1` |
| `deliberation.require_open_questions_resolved` | `True` |
| `deliberation.self_reflect_preamble` | `True` |

## crew

| Key | Default |
| --- | --- |
| `crew.profiles.default.launcher` | `'pi'` |
| `crew.profiles.default.provider` | `None` |
| `crew.routing` | `{}` |
| `crew.ship_mode` | `'local-only'` |

## done_gate

| Key | Default |
| --- | --- |
| `done_gate.enabled` | `True` |
| `done_gate.forbid_todo_markers` | `False` |
| `done_gate.max_finish_attempts` | `5` |
| `done_gate.min_deliverable_files` | `1` |
| `done_gate.require_deliverables` | `True` |
| `done_gate.require_qa_pass` | `True` |
| `done_gate.require_ralph_pass` | `True` |
| `done_gate.require_tests_green` | `True` |

## checker

| Key | Default |
| --- | --- |
| `checker.enabled` | `False` |
| `checker.timeout` | `120` |

## noop_guard

| Key | Default |
| --- | --- |
| `noop_guard.enabled` | `True` |
| `noop_guard.max_redispatch` | `2` |
| `noop_guard.producing_agents` | `['engineer', 'ralph']` |
| `noop_guard.treat_outputs_stage_as_producing` | `True` |

## gauntlet

| Key | Default |
| --- | --- |
| `gauntlet.accept_threshold` | `0.8` |
| `gauntlet.answer_key` | `True` |
| `gauntlet.critic` | `'critic'` |
| `gauntlet.enabled` | `True` |
| `gauntlet.exclude_agents` | `['critic']` |
| `gauntlet.final_verification` | `True` |
| `gauntlet.focus` | `[]` |
| `gauntlet.max_dispatches` | `500` |
| `gauntlet.max_rounds` | `0` |
| `gauntlet.preset` | `'standard'` |
| `gauntlet.scope` | `'all'` |
| `gauntlet.supersede_auto_refine` | `True` |

## overnight

| Key | Default |
| --- | --- |
| `overnight.container.allow_hosts` | `None` |
| `overnight.container.cpus` | `2` |
| `overnight.container.env_names` | `[]` |
| `overnight.container.image` | `'clk'` |
| `overnight.container.memory` | `'4g'` |
| `overnight.container.network` | `'clk-overnight'` |
| `overnight.container.pids` | `512` |

## team

| Key | Default |
| --- | --- |
| `team.backend` | `'auto'` |
| `team.enabled` | `False` |
| `team.handoff_at_context` | `90` |
| `team.hook` | `True` |
| `team.max_workers` | `4` |
| `team.nudge_minutes` | `30` |
| `team.scale.enabled` | `False` |
| `team.scale.load_ratio` | `1.5` |
| `team.scale.max_workers` | `4` |
| `team.scale.min_disk_free` | `15.0` |
| `team.scale.min_mem_free` | `20.0` |
| `team.scale.queue_depth` | `2` |
| `team.wip_per_worker` | `1` |

## routing

| Key | Default |
| --- | --- |
| `routing.code` | `'cheapest'` |
| `routing.hold_at` | `0.95` |
| `routing.plan` | `'strongest'` |

## Minimal example

```json
{
  "team": {
    "enabled": false,
    "backend": "auto",
    "max_workers": 4,
    "wip_per_worker": 1,
    "hook": true,
    "nudge_minutes": 30,
    "handoff_at_context": 90,
    "scale": {
      "enabled": false,
      "max_workers": 4,
      "load_ratio": 1.5,
      "min_mem_free": 20.0,
      "min_disk_free": 15.0,
      "queue_depth": 2
    }
  },
  "routing": { "code": "cheapest", "plan": "strongest", "hold_at": 0.95 }
}
```
