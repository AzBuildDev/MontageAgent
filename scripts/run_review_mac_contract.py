"""Added for review packaging: synthetic Windows-to-Mac v2 compatibility checks.
No fixture databases are shipped. Temporary databases are generated and removed.
Synthetic model acceptance is explicitly test-only; this is not production acceptance.
"""
from pathlib import Path
import sys,os,tempfile,importlib.util,json,hashlib
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
authority=ROOT/"contracts/mac-retrieval-v2-authority"
sys.path.insert(0,str(authority/"scripts"))
spec=importlib.util.spec_from_file_location("review_mac_authority",authority/"scripts/native_video_retrieval_v2.py")
mac=importlib.util.module_from_spec(spec);spec.loader.exec_module(mac)
from tests.test_native_video_retrieval_v2 import NativeVideoRetrievalV2Tests
helper=NativeVideoRetrievalV2Tests()
results=[]
for mode,conflict in [("fast",False),("standard",False),("conflict_review",False),("conflict_review",True)]:
 with tempfile.TemporaryDirectory(prefix="review-mac-v2-") as directory:
  p=Path(directory)
  source,database,contract,encoder,summary=helper._build(p,mode,conflict=conflict)
  before=database.read_bytes()
  result=mac.validate_retrieval_v2_database_readonly(database,contract=contract,test_only_allow_synthetic_fixture=True)
  if database.read_bytes()!=before:raise AssertionError("Mac validator changed database bytes")
  results.append({"mode":mode,"conflict":conflict,"accepted":True,"database_unchanged":True,"scope":"synthetic-test-only"})
print(json.dumps({"authority_revision":"2026-09-26-segment-status-1","cases":results},indent=2))

