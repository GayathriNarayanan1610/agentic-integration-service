# learn/crm_demo.py
import sys
import asyncio

_CRM = {
    "C-1001": {"name": "Acme Corp", "domain": "acme.io", "tier": "enterprise"},
    "C-2002": {"name": "Globex Ltd", "domain": "globex.com", "tier": "smb"},
}

class CustomerNotFound(Exception):
    pass

async def lookup_customer(customer_id: str) -> dict:
    rec = _CRM.get(customer_id)
    if rec is None:
        raise CustomerNotFound(customer_id)
    return {"customer_id": customer_id, **rec}

async def main(customer_id: str) -> None:
    try:
        result = await lookup_customer(customer_id)
        print(result)
    except CustomerNotFound as e:
        print(f"Customer not found: {e}")

if __name__ == "__main__":
    # sys.argv[1] is the first thing you type after the script name.
    # The fallback to "C-1001" avoids a crash if you run it with no argument.
    customer_id = sys.argv[1] if len(sys.argv) > 1 else "C-1001"
    asyncio.run(main(customer_id))