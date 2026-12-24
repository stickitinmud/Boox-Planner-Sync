import pymupdf
from boox_planner_sync.checklist import ChecklistConfig, ChecklistSlot, planner_slots
from boox_planner_sync.checklist_sync import apply_observations, checklist_state, sync_tasks
from boox_planner_sync.google_adapter import GoogleClient, GoogleConfig
from boox_planner_sync.state import State
from boox_planner_sync.zones import derive_zones

def obs(slot=3, text=None, box="printed", state="open"):
    s=ChecklistSlot(source="planner-top-priorities",
      provenance={"date":"2027-01-09","page":80,"kind":"day","slot":slot,"box_source":box},
      checkbox=pymupdf.Rect(0,0,11,11),row=pymupdf.Rect(0,0,200,20),box_source=box)
    return {"slot":s,"state":state,"ocr_text":text}

def test_no_ocr_no_task_and_tp_tph_dedupe(tmp_path):
    st,cfg=State(tmp_path/"s.json"),ChecklistConfig(enabled=True)
    r=apply_observations(st,[obs(text=None)],cfg,allow_backfill=True)
    assert r["skipped_no_text"]==1 and not checklist_state(st)["tasks"]
    r=apply_observations(st,[obs(text="Buy milk"),obs(text="Buy milk",box="hand-drawn")],cfg,allow_backfill=True)
    assert r["new"]==1 and r["skipped_duplicate"]==1
    assert list(checklist_state(st)["tasks"].values())[0]["title"]=="Buy milk"

def test_generic_legacy_never_synced_and_heals(tmp_path):
    st,cfg=State(tmp_path/"s.json"),ChecklistConfig(enabled=True)
    apply_observations(st,[obs(text="Buy milk")],cfg,allow_backfill=True)
    task=list(checklist_state(st)["tasks"].values())[0]
    task["title"]="Planner task 2027-01-09 item 3"; task["title_source"]="generic-fallback"
    class G:
        def __init__(self): self.n=0
        def list_checklist_tasks(self): return []
        def upsert_checklist_task(self,t): self.n+=1; return "g"
    g=G(); sync_tasks(st,cfg,None,g); assert g.n==0
    apply_observations(st,[obs(text="Buy milk")],cfg,allow_backfill=True)
    assert task["title"]=="Buy milk"
    sync_tasks(st,cfg,None,g); assert g.n==1

def test_google_title_ocr_only_no_uid_notes_dedupe_by_id(tmp_path):
    calls=[]
    def transport(method,url,headers,body):
        calls.append((method,url,body))
        if url.endswith("/users/@me/lists?maxResults=100"):
            return 200,{"items":[{"id":"L1","title":"Boox-Planner"}]}
        if method=="GET": return 200,{"items":[]}
        if method=="POST": return 200,{"id":"g1"}
        return 200,{}
    cfg=GoogleConfig(token_file=str(tmp_path/"t.json"),
                     checklist_tasks_list="Boox-Planner")
    client=GoogleClient(cfg,transport=transport)
    client._access_token=lambda:"x"
    task={"task_uid":"planner-task-2027-01-09-tp3@boox-planner-sync",
          "title":"Buy milk","state":"open","google_task_id":None,
          "provenance":{"date":"2027-01-09","slot":3}}
    assert client.upsert_checklist_task(task)=="g1"
    task["google_task_id"]="g1"; task["state"]="done"
    assert client.upsert_checklist_task(task)=="g1"
    bodies=[b for m,u,b in calls if m in ("POST","PATCH")]
    assert len(bodies)==2
    assert all(b["title"]=="Buy milk" and b["notes"]=="" for b in bodies)
    assert bodies[1]["status"]=="completed"

def test_jan11_tall_writing_no_phantom_rows():
    # Extract 2027-01-11: one item, slot 4 tick + tall "Jan 11"
    # spanning rows 3-5. Only slot 4 may classify non-empty.
    from boox_planner_sync.checklist import classify_slots
    slots=[]
    for n in range(1,7):
        y=100+(n-1)*20
        slots.append(ChecklistSlot(source="planner-top-priorities",
          provenance={"date":"2027-01-11","page":82,"kind":"day","slot":n},
          checkbox=pymupdf.Rect(170,y,181,y+11),
          row=pymupdf.Rect(170,y-4,430,y+16)))
    rects=[pymupdf.Rect(168,152,182,168),      # tick in slot 4
           pymupdf.Rect(190,138,215,178),      # tall J spanning 3-5, centre slot 4
           pymupdf.Rect(220,145,250,170)]      # "an 11"
    states=classify_slots(slots,rects)
    assert [s for s in states.values() if s!="empty"]==["done"]

def test_google_tasks_pagination_and_duplicate_heal(tmp_path):
    # Jan 14 dupes: existing task beyond page 1 was invisible,
    # so upsert POSTed a second "123". List must paginate, and
    # exact title+due duplicates already present must heal.
    calls=[]
    page1=[{"id":f"x{i}","title":f"other {i}","due":"2027-01-14T00:00:00.000Z"}
           for i in range(20)]
    page2=[{"id":"g123","title":"123","due":"2027-01-14T00:00:00.000Z"},
           {"id":"g123dup","title":"123","due":"2027-01-14T00:00:00.000Z"}]
    def transport(method,url,headers,body):
        calls.append((method,url,body))
        if url.endswith("/users/@me/lists?maxResults=100"):
            return 200,{"items":[{"id":"L1","title":"Boox-Planner"}]}
        if method=="GET" and "pageToken=tok2" in url:
            return 200,{"items":page2}
        if method=="GET":
            assert "maxResults=100" in url
            return 200,{"items":page1,"nextPageToken":"tok2"}
        return 200,{}
    cfg=GoogleConfig(token_file=str(tmp_path/"t.json"),
                     checklist_tasks_list="Boox-Planner")
    client=GoogleClient(cfg,transport=transport)
    client._access_token=lambda:"x"
    task={"task_uid":"planner-task-2027-01-14-tp4@boox-planner-sync",
          "title":"123","state":"open","google_task_id":None,
          "provenance":{"date":"2027-01-14","slot":4}}
    assert client.upsert_checklist_task(task)=="g123"
    assert not [c for c in calls if c[0]=="POST" and "/tasks" in c[1]
                and "lists?maxResults" not in c[1]]
    deletes=[c for c in calls if c[0]=="DELETE"]
    assert len(deletes)==1 and deletes[0][1].endswith("/tasks/g123dup")
    # Second slot, same title+date: same Google task, no new POST.
    task2=dict(task,task_uid="planner-task-2027-01-14-tp6@boox-planner-sync",
               provenance={"date":"2027-01-14","slot":6})
    assert client.upsert_checklist_task(task2)=="g123"
