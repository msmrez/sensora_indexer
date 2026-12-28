# Sensora v3 indexer

The list that buyers search. It is new and stands beside the old indexer, which is unchanged.

- **Invited sellers first.** A sensor sends its signed advert, and it is listed if its owner was invited. `run --open` lists everyone. The indexer checks the signatures, and that the IPv6 address was made from the sensor's key.
- **Each listing shows how far it can be trusted:** key only, owner known, or checked against a reference sensor. The operator sets this, never the seller.
- **It tests every sensor itself**, every ten minutes, the way a buyer would. Uptime comes from those tests only, never from what a seller says.
- **A sensor is known by its first key and first owner**, so its history stays when its address, key or owner changes, and a thief can't take it over.
- **It remembers every signed hour it was shown**, and reports a sensor that signs two versions of one.
- **Nobody can pay for a place.** The order is only the sort that was asked for.
- **An owner can withdraw a sensor** with a signed document, for example after a theft.
- **Sensors with made-up readings are left out** unless someone asks for them.
- **Buyers don't have to trust it.** Each result holds the sensor's own signed advert, and the sale happens with the sensor directly.
- **It can reach sensors for buyers without IPv6.** With `run --gateway`, `/v3/via/SENSOR_ID` stands in for the sensor's own address. The gateway can't change an answer unseen or read what was bought. It does see who asks which sensor.
- **People can pay with their wallet app.** With `--pay-links`, a sensor's quote becomes a link or QR code (BIP270) that opens the buyer's wallet with the price filled in. The wallet signs and hands the transaction over; this passes it on to the network, if it pays exactly that order and the sensor is there to deliver. It holds no key and can't change a payment. One order takes one payment. `paylink.py` says what happens when something fails.

It answers in JSON for a marketplace page and for AI agents alike. `GET /` explains every request.

## Run it

It uses `sensora_core` from the `sensora_agent` project (branch `v3-key-address`) and needs `cryptography`. Nothing else.

```
export PYTHONPATH=src:/path/to/sensora_agent
python -m sensora_indexer.v3 invite WALLET_KEY "Name of the owner"
python -m sensora_indexer.v3 run --port 8295
python -m sensora_indexer.v3 run --port 8295 --gateway --pay-links https://market.example/api/pay    # with payment links
python -m pytest -q tests/v3
```

It must run where IPv6 works, or every sensor will read as offline.

It shares its time fairly by the caller's address. If a web server stands in front, run both on one computer and have it add the caller to `X-Forwarded-For`, or all callers count as one.

The payment links need a name with https, since wallets accept nothing else. The marketplace passes `/api/pay` on to here, so its name will do.

## Not built yet

- Payment links have been tested with made-up transactions only, and not yet with a real wallet app.
- Reading adverts from the blockchain, so that several indexers can build the same list. For now sensors are sent to it.
- Defence against one person listing many fake sensors, beyond a limit of 200 per owner key.
- Ratings by buyers.
