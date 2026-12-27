# Contributing to GPUpeek

Run `python -m unittest discover -s tests -v` from the checkout. The tests use synthetic workloads, a temporary loopback server and a stand-in for `kubectl`. They require neither Kubernetes access nor a GPU.

- Keep cluster access read-only. Add a test for unavailable metrics, ambiguous ownership or incomplete schedules when changing the collector.
- Use invented pod names, users and device data in fixtures. Exclude kubeconfigs, real audit events, resource dumps and screenshots from live clusters.
- For UI changes, run `python -m gpupeek --demo`. Check the filters and expand a node at desktop and mobile widths. Capture the full demo and the expanded mixed-use node for `docs/images/` when the layout changes.
- In the pull request, describe the user-visible change, how you tested it, and any additional permissions it needs.
