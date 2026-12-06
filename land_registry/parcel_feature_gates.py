"""Code-controlled release gates for parcel features awaiting ops evidence."""

# Q7 policy is approved: resolved alerts live 90 days; backup expiry is capped
# at 30 days after deletion. Keep matching off until the deployed database and
# object-store backup/restore lifecycle is verified.
PARCEL_ALERTS_ENABLED = False

