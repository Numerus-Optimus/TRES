# Configs that solve no problem

Six-option UNO configs that solved **0 problems in every run** of the earlier **UNO 2.8.0**
searches (openEvolve + GA runs made before the move to TRES; their result files are not part of
this repo). Between them those runs covered the HS (121), CUTE UNO subset (425) and CUTE all
(727) problem sets. 24 of the 240 configs failed this way.

**UNO 2.9.3 may differ:** `primal_dual` + `inequality_constrained` + `TR` solves hs071 on 2.9.3
(the 2.8.0 bug is fixed), so re-check these with `python -m tres.core.run_batch --configs ...` before
relying on them.

| # | Name | constraint_relaxation_strategy | inequality_handling_method | hessian_model | inertia_correction_strategy | globalization_mechanism | globalization_strategy | Note |
|---|---|---|---|---|---|---|---|---|
| 1 | fail_01 | `feasibility_restoration` | `inequality_constrained` | `exact` | `primal_dual` | `TR` | `merit_function` |  |
| 2 | fail_02 | `feasibility_restoration` | `inequality_constrained` | `exact` | `primal_dual` | `TR` | `fletcher_filter_method` |  |
| 3 | fail_03 | `feasibility_restoration` | `inequality_constrained` | `exact` | `primal_dual` | `TR` | `waechter_filter_method` |  |
| 4 | fail_04 | `feasibility_restoration` | `inequality_constrained` | `exact` | `primal_dual` | `TR` | `funnel_method` |  |
| 5 | fail_05 | `feasibility_restoration` | `inequality_constrained` | `LSR1` | `primal_dual` | `TR` | `merit_function` |  |
| 6 | fail_06 | `feasibility_restoration` | `inequality_constrained` | `LSR1` | `primal_dual` | `TR` | `fletcher_filter_method` |  |
| 7 | fail_07 | `feasibility_restoration` | `inequality_constrained` | `LSR1` | `primal_dual` | `TR` | `waechter_filter_method` |  |
| 8 | fail_08 | `feasibility_restoration` | `inequality_constrained` | `LSR1` | `primal_dual` | `TR` | `funnel_method` |  |
| 9 | fail_09 | `feasibility_restoration` | `inequality_constrained` | `zero` | `primal_dual` | `TR` | `merit_function` |  |
| 10 | fail_10 | `feasibility_restoration` | `inequality_constrained` | `zero` | `primal_dual` | `TR` | `fletcher_filter_method` |  |
| 11 | fail_11 | `feasibility_restoration` | `inequality_constrained` | `zero` | `primal_dual` | `TR` | `waechter_filter_method` |  |
| 12 | fail_12 | `feasibility_restoration` | `inequality_constrained` | `zero` | `primal_dual` | `TR` | `funnel_method` |  |
| 13 | fail_13 | `feasibility_restoration` | `interior_point` | `exact` | `primal_dual` | `TR` | `merit_function` |  |
| 14 | fail_14 | `feasibility_restoration` | `interior_point` | `exact` | `primal_dual` | `TR` | `fletcher_filter_method` |  |
| 15 | fail_15 | `feasibility_restoration` | `interior_point` | `exact` | `primal_dual` | `TR` | `waechter_filter_method` |  |
| 16 | fail_16 | `feasibility_restoration` | `interior_point` | `exact` | `primal_dual` | `TR` | `funnel_method` |  |
| 17 | fail_17 | `feasibility_restoration` | `interior_point` | `LSR1` | `primal_dual` | `TR` | `merit_function` |  |
| 18 | fail_18 | `feasibility_restoration` | `interior_point` | `LSR1` | `primal_dual` | `TR` | `fletcher_filter_method` |  |
| 19 | fail_19 | `feasibility_restoration` | `interior_point` | `LSR1` | `primal_dual` | `TR` | `waechter_filter_method` |  |
| 20 | fail_20 | `feasibility_restoration` | `interior_point` | `LSR1` | `primal_dual` | `TR` | `funnel_method` |  |
| 21 | fail_21 | `feasibility_restoration` | `interior_point` | `zero` | `primal_dual` | `TR` | `merit_function` |  |
| 22 | fail_22 | `feasibility_restoration` | `interior_point` | `zero` | `primal_dual` | `TR` | `fletcher_filter_method` |  |
| 23 | fail_23 | `feasibility_restoration` | `interior_point` | `zero` | `primal_dual` | `TR` | `waechter_filter_method` |  |
| 24 | fail_24 | `feasibility_restoration` | `interior_point` | `zero` | `primal_dual` | `TR` | `funnel_method` |  |
