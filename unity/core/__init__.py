"""Share code between pipelines. Keep the state of each pipeline separate.

The caller supplies the modules and functions for its own pipeline.
The hooks parameter refers to the caller module. Read its current settings
at the point of use so that concurrent pipelines do not share settings.
"""
