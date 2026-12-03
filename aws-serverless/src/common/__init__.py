"""Shared business logic for the apartment automation Lambdas.

Ported from smoobu_data_new.py and checkinscan_data.py. The in-memory
``future_bookings`` dicts and the SQLite guest database are replaced by
DynamoDB (see ``store``); secrets are read from Secrets Manager (see
``config``); the rclone->Dropbox PDF upload is replaced by S3 (see ``cebelca``).
"""
