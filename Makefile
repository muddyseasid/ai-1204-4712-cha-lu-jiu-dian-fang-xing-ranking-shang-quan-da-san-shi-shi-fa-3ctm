.PHONY: test demo degraded serve

test:
	PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

demo:
	PYTHONPATH=src python3 -m hotel_offer_rank.cli demo

degraded:
	PYTHONPATH=src python3 -m hotel_offer_rank.cli degraded

serve:
	PYTHONPATH=src python3 -m hotel_offer_rank.server --host 0.0.0.0 --port 8000
