import argparse
import ast
from datetime import date
from importlib import metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from urllib.request import Request, urlopen
from urllib.error import URLError
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

SKIP = {".git", ".depyore", ".venv", "venv", "node_modules", "__pycache__", "dist", "build"}
MAP = {"PIL":"Pillow","sklearn":"scikit-learn","cv2":"opencv-python","yaml":"PyYAML"}


def run(args, cwd, capture=False):
    exe = shutil.which(str(args[0]))
    if not exe:
        raise ValueError(f"Install {args[0]} and add it to PATH.")
    return subprocess.run([exe,*map(str,args[1:])], cwd=cwd, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None, timeout=300).stdout


def read_json(path):
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else {}


def scan(root, cutoff=None):
    info = tomllib.loads((root/"pyproject.toml").read_text(encoding="utf8")) if (root/"pyproject.toml").exists() else {}
    py = info.get("project", {})
    node = read_json(root/"package.json")
    req = list(py.get("dependencies", []))
    if (root/"requirements.txt").exists():
        req += [s.split(" #")[0].strip() for s in (root/"requirements.txt").read_text().splitlines() if s.strip() and not s.lstrip().startswith("#")]
    evidence = "explicit date"
    if not cutoff:
        evidence = "latest Git commit touching this project"
        result = subprocess.run(["git","log","-1","--format=%cs","--","."],cwd=root,capture_output=True,text=True) if shutil.which("git") else None
        cutoff = result.stdout.strip() if result and result.returncode==0 else None
    if cutoff:
        date.fromisoformat(cutoff)
    imports, local, node_imports = set(), set(), set()
    py_files = False
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".")]
        for name in files:
            p = Path(folder)/name
            if p.suffix==".py":
                py_files = True
                local.add(p.stem)
                if name=="__init__.py":
                    local.add(p.parent.name)
                try:
                    tree = ast.parse(p.read_bytes())
                except (SyntaxError, ValueError):
                    continue
                for n in ast.walk(tree):
                    if isinstance(n,ast.Import):
                        imports.update(a.name.split(".")[0] for a in n.names)
                    elif isinstance(n,ast.ImportFrom) and not n.level and n.module:
                        imports.add(n.module.split(".")[0])
            elif p.suffix in {".js",".mjs",".cjs",".ts"}:
                for spec in re.findall(r"""(?:\brequire\(\s*|\bfrom\s+|\bimport\s+)["']([^"']+)""",p.read_text(encoding="utf8",errors="replace")):
                    if spec[0].isalnum() or spec.startswith("@"):
                        node_imports.add("/".join(spec.split("/")[:2]) if spec.startswith("@") else spec.split("/")[0])
    declared = {canonicalize_name(Requirement(s).name) for s in req}
    candidates = sorted(n for n in imports-local-sys.stdlib_module_names if canonicalize_name(MAP.get(n,n)) not in declared)
    if node_imports and shutil.which("node"):
        builtins = json.loads(run(["node","-p","JSON.stringify(require('module').builtinModules)"],root,True))
        node_imports.difference_update(builtins)
    def hint(file, fallback):
        return (root/file).read_text().strip() if (root/file).is_file() else fallback
    return dict(date=cutoff,date_source=evidence if cutoff else "unknown",python_project=py_files or bool(req) or bool(info),
                node_project=(root/"package.json").is_file(),python=hint(".python-version",py.get("requires-python")),
                node=hint(".nvmrc",node.get("engines",{}).get("node")),requirements=req,
                missing_import_candidates=candidates,node_import_candidates=sorted(n for n in node_imports if not n.startswith("node:") and n not in {**node.get("dependencies",{}),**node.get("devDependencies",{}),**node.get("peerDependencies",{}),**node.get("optionalDependencies",{})}))


def restore(root, info, target, verify=None):
    if not info["date"]:
        raise ValueError("No Git date available. Supply --date YYYY-MM-DD.")
    if not (info["python_project"] or info["node_project"]):
        raise ValueError("No supported Python or Node project found.")
    script = root/verify if verify else None
    if script and (not script.is_file() or script.suffix not in {".py",".js",".cjs",".mjs"}):
        raise ValueError("--verify needs an existing Python or JavaScript test script.")
    target.mkdir(parents=True,exist_ok=False)
    packages = []
    node_exe = shutil.which("node")
    if info["python_project"]:
        env = target/"venv"
        run(["uv","venv","--python",info["python"] or sys.executable,env],root)
        python = env/("Scripts/python.exe" if os.name=="nt" else "bin/python")
        info = dict(info, python_before=sys.version.split()[0],
                    python_recovered=run([python,"-c","import platform;print(platform.python_version())"],root,True).strip())
        req = target/"requirements.in"
        req.write_text("\n".join(info["requirements"])+"\n")
        lock = target/"requirements.txt"
        run(["uv","pip","compile","--python",python,"--only-binary",":all:","--exclude-newer",info["date"]+"T23:59:59Z",req,"-o",lock],root)
        run(["uv","pip","sync","--python",python,"--only-binary",":all:",lock],root)
        for line in lock.read_text().splitlines():
            m = re.match(r"^([\w.-]+)==([^\s;]+)",line)
            if m:
                name,version=m.groups()
                try: installed=metadata.version(name)
                except metadata.PackageNotFoundError: installed=None
                packages.append(dict(ecosystem="PyPI",name=name,before=installed,recovered=version))
    if info["node_project"]:
        work = target/"node"
        work.mkdir()
        for name in ("package.json","package-lock.json"):
            if (root/name).is_file(): shutil.copyfile(root/name,work/name)
        requested = info["node"]
        current = run(["node","-p","process.versions.node"],root,True).strip()
        recovered_node = current
        if requested and re.fullmatch(r"v?[0-9]+(?:\.[0-9]+){0,2}", requested):
            requested = requested.lstrip("v")
            if current != requested and not current.startswith(requested + "."):
                runtimes = target/"runtime"
                runtimes.mkdir()
                run(["npm","install","--prefix",runtimes,"--no-audit","--no-fund","--before",
                     info["date"]+"T23:59:59Z","node@"+requested],runtimes)
                node_exe = runtimes/"node_modules/node/bin"/("node.exe" if os.name=="nt" else "node")
                if not node_exe.exists() and os.name=="nt":
                    node_exe = runtimes/"node_modules/node/node.exe"
                recovered_node = run([node_exe,"-p","process.versions.node"],root,True).strip()
        info = dict(info, node_before=current, node_recovered=recovered_node)
        locked=(work/"package-lock.json").exists()
        run(["npm","ci" if locked else "install","--ignore-scripts","--no-audit","--no-fund","--engine-strict","--node-version="+recovered_node,*([] if locked else ["--before",info["date"]+"T23:59:59Z"])],work)
        lock=read_json(work/"package-lock.json")
        for key,pkg in lock.get("packages",{}).items():
            if key.startswith("node_modules/") and "version" in pkg:
                name=key.rsplit("node_modules/",1)[1]
                old=read_json(root/key/"package.json").get("version")
                packages.append(dict(ecosystem="npm",name=name,before=old,recovered=pkg["version"]))
    if script:
        if script.suffix==".py" and info["python_project"]:
            run([python,script],root)
        elif script.suffix!=".py" and info["node_project"]:
            shutil.copytree(root,work,dirs_exist_ok=True,ignore=shutil.ignore_patterns(*SKIP,"package*.json"))
            run([node_exe,work/script.relative_to(root)],work)
        else:
            raise ValueError("Test script language does not match the recovered project.")
    return dict(**info,packages=packages,verification="passed" if script else "not run",
                warning="Historical dependencies can contain known vulnerabilities. Review before deployment.")


def audit(packages):
    findings=[]
    for start in range(0,len(packages),100):
        batch=packages[start:start+100]
        queries=[{"package":{"name":p["name"],"ecosystem":p["ecosystem"]},"version":p["recovered"]} for p in batch]
        req=Request("https://api.osv.dev/v1/querybatch",json.dumps({"queries":queries}).encode(),{"Content-Type":"application/json"})
        with urlopen(req,timeout=30) as response: results=json.load(response)["results"]
        for p,result in zip(batch,results,strict=True):
            findings.extend({"package":p["name"],"advisory":v["id"]} for v in result.get("vulns",[]))
    return findings


def main(argv=None):
    parser=argparse.ArgumentParser(prog="depyore")
    sub=parser.add_subparsers(dest="cmd",required=True)
    for cmd in ("scan","restore","investigate"):
        p=sub.add_parser(cmd)
        p.add_argument("path",nargs="?",default=".")
        p.add_argument("--date")
        if cmd!="scan":
            p.add_argument("--verify",required=cmd=="investigate")
            p.add_argument("--audit",action="store_true")
        if cmd=="investigate":
            p.add_argument("--try-pin",action="append",required=True,help="Python candidate, e.g. click==8.1.7")
    a=parser.parse_args(argv)
    try:
        root=Path(a.path).resolve()
        if not root.is_dir(): raise ValueError("Choose an existing project directory.")
        info=scan(root,a.date)
        if a.cmd=="scan":
            print(json.dumps(info,indent=2))
            return 0
        base=root/".depyore"
        base.mkdir(exist_ok=True)
        out=Path(tempfile.mkdtemp(prefix="run",dir=base))
        report=restore(root,info,out/"environment",a.verify)
        if a.cmd=="investigate":
            if Path(a.verify).suffix!=".py": raise ValueError("Pin investigation currently supports Python tests.")
            findings=[]
            for pin in a.try_pin:
                if not re.fullmatch(r"[\w.-]+==[\w.+!-]+",pin): raise ValueError("Supply an exact name==version.")
                with tempfile.TemporaryDirectory() as tmp:
                    trial=Path(tmp)/"venv"
                    baseline=out/"environment/venv"/("Scripts/python.exe" if os.name=="nt" else "bin/python")
                    run(["uv","venv","--python",baseline,trial],root)
                    exe=trial/("Scripts/python.exe" if os.name=="nt" else "bin/python")
                    run(["uv","pip","sync","--python",exe,"--only-binary",":all:",out/"environment/requirements.txt"],root)
                    run(["uv","pip","install","--python",exe,"--only-binary",":all:","--no-deps",pin],root)
                    try: run([exe,root/a.verify],root)
                    except subprocess.CalledProcessError: status="test failed after changing pin"
                    else: status="passed"
                    findings.append({"pin":pin,"result":status})
            report["investigation"]=findings
        if a.audit: report["advisories"]=audit(report["packages"])
        (out/"report.json").write_text(json.dumps(report,indent=2))
        for pkg in report["packages"]:
            print(f"{pkg['name']:24} {pkg['before'] or 'absent':14} -> {pkg['recovered']}")
        print(f"Verification: {report['verification']}\n{report['warning']}\nReport: {out/'report.json'}")
        for finding in report.get("investigation",[]): print(finding["pin"],finding["result"])
        return 0
    except (OSError,ValueError,subprocess.SubprocessError,URLError) as e:
        print(f"Depyore: {e}",file=sys.stderr)
        return 1
