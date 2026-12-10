import sys
import json


def add(a: int, b: int) -> int:
    return a + b


for line in sys.stdin:
    request = json.loads(line)

    method = request["method"]
    params = request["params"]

    if method == "add":
        result = add(**params)

        response = {
            "jsonrpc": "2.0",
            "id": request["id"],
            "result": result
        }

        print(json.dumps(response), flush=True)
