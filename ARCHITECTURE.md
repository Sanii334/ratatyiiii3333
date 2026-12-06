# Architecture

The asynchronous Telegram interface calls separate payment and subscription API clients. SQLite stores subscription states, orders, trial claims, and referral decisions. CI runs tests against isolated test data and mocks all external integrations.
