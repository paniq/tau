"""Browser front end for tau: an HTTP server plus a single-page client.

Standard library only, like the rest of the runtime. The web layer never renders
agent state itself beyond JSON: the browser owns presentation.
"""