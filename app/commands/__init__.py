"""Reschedulable steps of an order item (Command pattern): generate the bill and settle it.

A step is an object that can run now (first start, answer of the previous step) or later (a
scheduled ``payments.item.retry``), with the same code in both cases. Each command changes the item
and writes its message to the outbox in the caller's transaction (RNF-6).
"""
