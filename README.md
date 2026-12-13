# kotak-recorder

Minute-by-minute option-chain recorder for Engine-1 (Kotak Neo Trade API).
Saves NIFTY, BANKNIFTY, SENSEX, GOLDM and CRUDEOILM nearest-expiry chains
to `/opt/engine/data/market.db` during market hours. Uses only the
consumer key (market data); it cannot place orders. No keys are stored here.
