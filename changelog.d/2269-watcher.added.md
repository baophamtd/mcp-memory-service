- **A reference job watcher under `examples/job-watcher` (#2269).**
  It watches one store for memories tagged `job`, claims a pending one with a
  conditional `memory_update`, runs a local command and writes the outcome back. A job
  can only name an action from a file on the worker's machine; it never supplies a
  command or arguments. The watcher refuses to start unless its token's scope is exactly
  `read:<store> write:<store>`, the hub rejects cross-store reads and anonymous writes,
  the store is not a shared one and the actions file is not writable by others.
  Standard library only.
