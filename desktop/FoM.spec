from pathlib import Path
import importlib.util
root=Path(SPECPATH).parent
src=root/'desktop'
# FoM Desktop v1.0.0 PyInstaller spec
# Ship frozen full source for preview copies and trust anchor; candidates only overlay editable hashed files.
FOM_DISPLAY_VERSION='1.0.0'
datas=[(str(src/'ui'),'desktop/ui'),(str(src/'examples'),'desktop/examples'),(str(src/'FoM.ico'),'desktop'),(str(root/'fom'),'forge_base/fom'),(str(root/'evals'),'forge_base/evals'),(str(root/'evals'),'evals'),(str(root/'extensions'),'forge_base/extensions'),(str(root/'extensions'),'extensions'),(str(root/'tests'),'forge_base/tests'),(str(root/'scripts'),'forge_base/scripts'),(str(src/'ui'),'forge_base/desktop/ui'),(str(src/'examples'),'forge_base/desktop/examples'),(str(src/'FoM.ico'),'desktop/forge_base/desktop')]
for n in ['app.py','bridge.py','attachments.py','forge_runtime.py','forge_bridge.py','forge_host.py','forge_cli.py','forge_evidence.py','forge_ui.js','FoM.spec','README.md','EXTENSIONS.md','FoM.ico']:
 datas.append((str(src/n),'forge_base/desktop'))
 if n in ('forge_ui.js','README.md','EXTENSIONS.md','FoM.ico'):
  datas.append((str(src/n),'desktop'))
datas += [(str(root/n),'forge_base') for n in ('fom_cli.py','README.md')]
hidden=[
 'webview.platforms.edgechromium','webview.platforms.winforms','fom.__main__','desktop.forge_evidence','desktop.forge_bridge','desktop.forge_runtime','fom.selfmod',
 'fom.engine','fom.engine.providers','fom.engine.store','fom.engine.context','fom.engine.tools','fom.engine.hooks','fom.engine.loop','fom.engine.service','fom.engine.cli',
 'fom.engine.registry','fom.engine.router','fom.engine.usage_ledger','fom.engine.gateway','fom.engine.sessions_hub','fom.engine.slash','fom.engine.translator',
 'fom.runtime','fom.runtime.job_object','fom.runtime.checkpoint','fom.runtime.budget','fom.runtime.guard','fom.runtime.redact','fom.runtime.db','fom.runtime.text_index',
 'fom.protocol','fom.protocol.trust','fom.protocol.memory','fom.protocol.mcp_client','fom.protocol.skills','fom.protocol.adaptation','fom.protocol.epoch_gc','fom.protocol.proprioception','fom.protocol.reflexes','fom.protocol.limb','fom.protocol.vectors','fom.protocol.plugins',
 'fom.orchestrator','fom.orchestrator.dag','fom.orchestrator.verifier','fom.orchestrator.worktree','fom.orchestrator.subagent','fom.orchestrator.scheduler','fom.orchestrator.workflow','fom.orchestrator.swarm',
 'evals','evals.runner','evals.benchmarks.limb_evolution','evals.benchmarks.model_spine',
 'http.server','ssl','shlex','webbrowser','getpass','email.utils','urllib.request','selectors','platform','ctypes','uuid','fnmatch','hashlib','secrets','logging','http.client','socket','queue','xml.etree.ElementTree','zipfile','PIL',
]
# Entry points: trusted desktop launcher, trusted CLI. forge_host is imported inside frozen bootstrap, never from overlay.
a=Analysis([str(root/'desktop/__main__.py'),str(root/'desktop/forge_cli.py')], pathex=[str(root)], binaries=[], datas=datas, hiddenimports=hidden+['desktop.test_entry'], excludes=['tkinter','numpy','pytest','setuptools'])
pyz=PYZ(a.pure)
common=[]
def entry(script,name,console):
 scripts=common+[next(s for s in a.scripts if s[0]==script)]
 return EXE(pyz,scripts,[],exclude_binaries=True,name=name,console=console,upx=False,icon=str(src/'FoM.ico'))
client=entry('__main__','FoM Desktop',False)
cli=entry('forge_cli','fom',True)
coll=COLLECT(client,cli,a.binaries,a.datas,strip=False,upx=False,name='FoM Desktop')
