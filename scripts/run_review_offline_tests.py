"""Run offline source tests without exporting or loading private baseline databases.
Added for review packaging; original test code is unchanged.
"""
from pathlib import Path
import sys,os,tempfile,socket,json,unittest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.chdir(ROOT)
tempfile.tempdir=os.environ.get("TEMP",str(ROOT/".test-tmp"))
Path(tempfile.tempdir).mkdir(parents=True,exist_ok=True)
os.environ["HF_HUB_OFFLINE"]="1"
os.environ["TRANSFORMERS_OFFLINE"]="1"
_original_connect=socket.socket.connect
def _offline_connect(self,address):
    if isinstance(address,tuple) and address[0] not in {"localhost","127.0.0.1","::1"}:
        raise RuntimeError("Offline review tests prohibit external network connections")
    return _original_connect(self,address)
socket.socket.connect=_offline_connect
suite=unittest.defaultTestLoader.discover(str(ROOT/"tests"),pattern="test_*.py",top_level_dir=str(ROOT))
from tests.test_native_video_retrieval_delivery import NativeVideoRetrievalDeliveryTests,SOURCE_DATABASE
if not SOURCE_DATABASE.exists():
    NativeVideoRetrievalDeliveryTests.__unittest_skip__=True
    NativeVideoRetrievalDeliveryTests.__unittest_skip_why__="Private legacy v1 baseline database and Mac reference intentionally excluded"
result=unittest.TextTestRunner(verbosity=2).run(suite)
summary={"run":result.testsRun,"passed":result.testsRun-len(result.skipped)-len(result.failures)-len(result.errors),"skipped":[{"test":t.id(),"reason":r} for t,r in result.skipped],"failures":[t.id() for t,_ in result.failures],"errors":[t.id() for t,_ in result.errors],"successful":result.wasSuccessful()}
if len(sys.argv)>1:Path(sys.argv[1]).write_text(json.dumps(summary,indent=2),encoding="utf-8")
sys.exit(0 if result.wasSuccessful() else 1)

