## How to be a great contributor
### Rules
- Preserve human attention
- Make a compelling case for the proposed changes, ***the burden of proof is on the proposer***

### Success criteria
- [x] Quantify **+ve** value of changes through representative experiments (i.e. not overfitting to a specific scenario)
- [x] Identify the minimum abstraction to build upon, and where performance gains may have hidden future costs
- [x] Identify challenges & tradeoffs frontier agents don't surface, and why it's important

### Why this criteria
- Over abstraction is the largest risk we face building durable coordination primitives 
- Build for what agents still need tomorrow, even if they're "superintelligent"
- Great human intuition is rare, and the ability to identify unforeseen failure modes is what separates good to great

### What we're building towards
- Software that compounds as agents become increasingly capable, especially w.r.t. coordination abilities
- Giving agents leverage for actuating in the continuous world, operating between the harness and the world

### Why the harness may not eat this layer
- Agents have discrete, partial views of the continuous world, and are fundamentally bottlenecked by their control loop frequency to act in the environment
- Multi-agent coordination will likely evolve in tandem with the super intelligence exponential (i.e. problem space continuously evolves)
- Optimal coordination and communication looks different across the vast domains and use cases

### Pre-push check
Pull requests run only a Linux smoke in CI (the tests on Python 3.12 and the package check). The full matrix, with macOS, Arm, Python 3.13 and 3.14 and the C locale, runs on main, on tags, and on a PR labelled `full-ci`. Cover your own OS before you push:

```sh
git config core.hooksPath tools/githooks
```

With `core.hooksPath` set, `tz init` leaves its own git hooks out of this checkout, so run `tz init` again in each new worktree.

The hook runs the fast test dirs plus the replay in about a minute. `TZ_PREPUSH=full` runs the whole suite, and `TZ_PREPUSH=0` skips it.
