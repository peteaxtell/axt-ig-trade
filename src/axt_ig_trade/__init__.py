from .client import IGRestClient, IGStreamingClient, Resolution

IGTradeClient = IGRestClient

__all__ = [
    "IGRestClient",
    "IGStreamingClient",
    "IGTradeClient",
    "Resolution",
]
