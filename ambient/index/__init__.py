"""Video index: ingest -> segment -> caption -> embed -> search.

A library with no imports from ``ambient.server`` so the server (REST, MCP
server mode) and local mode (MCP ``--local``) share it. See
docs/video-index-interfaces.md for the interfaces and agreed decisions.
"""
