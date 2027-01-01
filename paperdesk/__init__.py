"""paperdesk - a multi-bot paper-trading desk for Binance USD-M futures.

Design rules:
  * Standard library only. No pip installs, no compiled wheels, no paid services.
  * Public market data only. No Binance API keys are ever needed for paper trading.
  * The LLM proposes a direction. Python code owns size, stops, leverage and vetoes.
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
