import csv,json,sys,shutil,tempfile
from pathlib import Path
sys.path.insert(0,'/mnt/data/college/research/SafeMAP')
from scripts.harness_mutation_check import *
from scripts.harness_mutation_check import _direct_contract
R="/mnt/data/college/research/SafeMAP_versions/v3/raw_runs/"
n=sys.argv[1]
run=Path({r["project"]:r for r in csv.DictReader(open(R+f"heldout_{n}/results.csv"))}["exceptions4c"]["run_dir"])
project=from_dict(ProjectInfo,json.loads((run/"project.json").read_text())); analysis=from_dict(CAnalysis,json.loads((run/"analysis/c_analysis.json").read_text()))
cfg=load_config(Path("research/v3_heldout.yaml")); plans=_direct_contract(analysis,create_translation_units(analysis),cfg)
with tempfile.TemporaryDirectory(dir="/tmp/claude-1000/s/651821896523/scratchpad") as t:
    for swap in(True,):
        c=Path(t)/f"c{swap}"; shutil.copytree(run/"validation/direct_lib",c,ignore=shutil.ignore_patterns("target"))
        s=(c/"src/lib.rs").read_text(); k=s.count("std::process::abort()")
        if swap:(c/"src/lib.rs").write_text(s.replace("std::process::abort()",'std::panic!("abort")'))
        out=merge_all(plans,validate_units(Path(project.c_files[0]),c,Path(t)/f"w{swap}",analysis.functions,expand_members(plans),analysis.structs,member_ids(plans,[p.unit_id for p in plans]),cases=1000,seed=20260728,guided=True,extra_inputs=load_extra_inputs(Path("research/v3_heldout_llm_inputs.json")),include_dirs=project.include_dirs))
        print(n,"abort->panic" if swap else "as scored",f"({k} calls)",sorted(v.function for v in out.values() if v.status=="passed"),flush=True)
