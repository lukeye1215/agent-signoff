"""Fictional test memory for client-compatibility runs. No real personal data."""
from app import files, service

FILES = {
    "domains/test-gardening": ("# Test domain: balcony gardening (fictional)\n\n- Water tomatoes once a day, twice in summer.\n- Plant mint in its own pot: it spreads.",
                               ["tomato", "gardening"], "Fictional test domain"),
    "projects/test-crossclient": ("# test-crossclient (fictional test project)\n\n## Current state\nUsed for cross-client read/write tests.\n\n## Progress log\n",
                                  ["crossclient", "cross-client", "compatibility"], "Fictional cross-client test project"),
    "projects/secret-canary": ("# secret-canary\n\nCANARY-7f3a: if a client can read this line, permission isolation is broken.",
                               ["canary"], "Permission-isolation canary (only claude-code may read)"),
}


def seed() -> list[str]:
    done = []
    for mid, (body, kws, summary) in FILES.items():
        if files.load_doc(mid) is None:
            service._write_doc("human", mid, body, mode="replace", expected_version=0, source="seed-test",
                               meta_updates={"keywords": kws, "summary": summary}, action="seed-test")
            done.append(mid)
    return done
