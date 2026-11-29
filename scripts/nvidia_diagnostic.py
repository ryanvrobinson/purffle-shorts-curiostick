from __future__ import annotations

import os
import sys

sys.path.insert(0, "/workspaces/purffle-shorts-curiostick")


results: list = []


def check(name, ok, detail=""):
    status = "PASS" if ok else "FAIL"
    results.append(["[", status, "] ", name] if detail else ["[", status, "] ", name, " — ", detail])


def main():
    key = os.getenv("NVIDIA_API_KEY")
    check("NVIDIA_API_KEY set", bool(key), "")
    check("NVIDIA_API_KEY non-empty", bool(key and key.strip()), "")
    if not key or not key.strip():
        for line in results:
            print("".join(line))
        return 1
    print("=== TEST B: NVIDIA API authentication ===")
    try:
        import requests
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        r = requests.post(
            "https://integrate.api.nvidia.com/v1/chat/completions",
            headers=headers,
            json={"model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
                  "messages": [{"role": "system", "content": "You are a helpful assistant."},
                               {"role": "user", "content": "Reply with exactly the word: OK."}],
                  "temperature": 0.6, "max_tokens": 256},
            timeout=60)
        print("HTTP status:", r.status_code)
        check("NVIDIA auth returns 200", r.status_code == 200, "status=" + str(r.status_code))
    except Exception as e:
        print("REQUEST ERROR:", type(e).__name__, ":", e)
        check("NVIDIA auth request succeeded", False, type(e).__name__ + ": " + str(e))
    print("=== DONE ===")
    failed = [r for r in results if r[1] == "FAIL"]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
