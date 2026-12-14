"""Compatibility entry point for the interactive SMTP configuration command."""
from .operations.hardware.smtp_setup import ConfigurationSavedError, main, save_configuration

__all__ = ['ConfigurationSavedError', 'main', 'save_configuration']


if __name__ == '__main__':
    raise SystemExit(main())
