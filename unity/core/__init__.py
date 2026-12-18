"""Share code between pipelines. Keep the state of each pipeline separate.

The hooks parameter gives the shared functions access to the settings and
operations of the active pipeline. Each pipeline has its own instances.
"""
