import json,sqlite3,sys
from pathlib import Path
p=Path(sys.argv[1]).resolve(strict=True)
with sqlite3.connect(p.as_uri()+'?mode=ro',uri=True) as c:
    names=[r[0] for r in c.execute("select name from sqlite_master where type='table' order by name")]
    counts={n:c.execute('select count(*) from "'+n.replace('"','""')+'"').fetchone()[0] for n in names}
    result={'scope':'read-only counts of actual producer database; never creates schema or rows','integrity_check':c.execute('pragma integrity_check').fetchone()[0],'foreign_key_errors':len(c.execute('pragma foreign_key_check').fetchall()),'rows':counts}
with Path(sys.argv[2]).open('x',encoding='utf8') as h: json.dump(result,h,indent=2)
