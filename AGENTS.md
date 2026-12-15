# `graph_node` Project Guidelines

## Feature & Usage Documentation

Always maintain clear, practical usage documentation in **`USAGE.md`** at the repository root (linked from `README.md`) so neither the user nor future agent sessions have to spend time reading source code to figure out how something works:

1. **When implementing a new feature**:
   - After finishing the implementation, add a section to `USAGE.md` documenting how to use it.
   - Include:
     - Entry points, commands, CLI flags, API/MCP methods, or UI workflows.
     - Required configuration, environment variables, or prerequisites.
     - Concrete usage examples with expected inputs and outputs.

2. **When using an undocumented existing feature**:
   - If you have to read through the codebase to understand how an existing feature works in order to use it, document how to use it in `USAGE.md` right away so the next session doesn't have to repeat the same code archaeology.
