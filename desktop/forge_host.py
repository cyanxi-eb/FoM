"""Opaque worker used by the frozen launcher. Stdlib only, never loaded from candidates."""
import sys, os, json
from pathlib import Path

ROOT=Path(getattr(sys,'_MEIPASS', Path(__file__).resolve().parents[1]))
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))

def main(argv):
    mode=argv[0] if argv else ''
    if mode in ('--selftest-run','--run-unittest'):
        # Tests run in the disposable copy; frozen workers use this same interpreter
        # with an explicit trusted unittest entry instead of `-m unittest`.
        import subprocess, hashlib, time
        cwd=argv[1]
        if getattr(sys,'frozen',False):
            cmd=[sys.executable,'--run-unittest','discover','-s',str(Path(cwd)/'tests'),'-t',cwd]
        else:
            cmd=[sys.executable,'-m','unittest','discover','-s',str(Path(cwd)/'tests'),'-t',cwd]
        env=os.environ.copy();env['PYTHONPATH']=cwd+os.pathsep+env.get('PYTHONPATH','')
        p=subprocess.run(cmd,cwd=cwd,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        result=Path(cwd).parent/'selftest.json'
        result.write_text(json.dumps({'ok':p.returncode==0,'code':p.returncode,'output':p.stdout.decode('utf8','replace')[-1800:],'at':time.time(),'trusted_tests_sha':hashlib.sha256((ROOT/'forge_base/fom/selfmod.py' if getattr(sys,'frozen',False) else ROOT/'fom/selfmod.py').read_bytes()).hexdigest()}),encoding='utf8')
        return 0
    if mode=='--forge-smoke':
        # Only the frozen CLI uses this branch; it launches the explicit generation
        # with a probe bound to the active verification token.
        if not getattr(sys,'frozen',False): return 2
        preview=os.environ.get('FOM_SELF_PREVIEW');token=os.environ.get('FOM_SELF_PROBE_TOKEN')
        if not preview or not token: return 4
        import subprocess
        script=str(ROOT/'forge_base'/'desktop'/'app.py')
        return subprocess.run([sys.executable,'--generation-exec',preview,script,'--forge-smoke','--probe-token',token,'--preview-id',preview],env=os.environ.copy()).returncode
    if mode=='--forge-worker':
        from fom.selfmod import worker_main
        return worker_main(argv[1:])
    if mode=='--launch-ui':
        from desktop import forge_runtime as rt
        token=os.environ.get('FOM_FORGE_TOKEN')
        pid=os.environ.get('FOM_FORGE_PID')
        if not token or not pid:return 3
        state=rt.state_dir(); launch=rt.read_json(state/'launch.json',{})
        if rt.sha(token.encode())!=launch.get('token_sha') or launch.get('pid')!=pid:return 3
        import subprocess
        env=os.environ.copy()
        for k in ('FOM_FORGE_TOKEN','FOM_FORGE_PID'):env.pop(k,None)
        def run_generation(target, args):
            if getattr(sys,'frozen',False):
                cmd=[str(ROOT.parent/'fom.exe'),'--generation-exec',target,str(ROOT/'forge_base'/'desktop'/'app.py'),*args]
            else:
                cmd=[sys.executable,str(ROOT/'fom_cli.py'),'--generation-exec',target,str(ROOT/'desktop'/'app.py'),*args]
            return subprocess.run(cmd,env=env).returncode
        if '--forge-smoke' in argv:
            if launch.get('mode')!='smoke':return 4
            return run_generation(launch['candidate'],['--forge-smoke','--probe-token',launch.get('probe',''),'--preview-id',launch['candidate']])
        return run_generation(launch.get('generation','base'),[])
    return 2

if __name__=='__main__':sys.exit(main(sys.argv[1:]))
