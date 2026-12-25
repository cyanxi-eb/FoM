from pathlib import Path
import importlib.util
root=Path(SPECPATH).parent
src=root/'desktop'
# Ship frozen full source for preview copies and trust anchor; candidates only overlay editable hashed files.
datas=[(str(src/'ui'),'desktop/ui'),(str(src/'examples'),'desktop/examples'),(str(src/'FoM.ico'),'desktop'),(str(root/'fom'),'forge_base/fom'),(str(root/'tests'),'forge_base/tests'),(str(root/'scripts'),'forge_base/scripts'),(str(src/'ui'),'forge_base/desktop/ui'),(str(src/'examples'),'forge_base/desktop/examples'),(str(src/'FoM.ico'),'desktop/forge_base/desktop')]
for n in ['app.py','bridge.py','attachments.py','forge_runtime.py','forge_bridge.py','forge_host.py','forge_cli.py','forge_ui.js','README.md','EXTENSIONS.md','FoM.ico']:
 datas.append((str(src/n),'forge_base/desktop'))
 if n in ('forge_ui.js','README.md','EXTENSIONS.md','FoM.ico'):
  datas.append((str(src/n),'desktop'))
datas += [(str(root/n),'forge_base') for n in ('fom_cli.py','README.md')]
hidden=['webview.platforms.edgechromium','webview.platforms.winforms','fom.__main__','http.server','ssl','shlex','webbrowser','getpass','email.utils','urllib.request','selectors','platform','ctypes','uuid','fnmatch','hashlib','secrets','logging','http.client','socket','queue','xml.etree.ElementTree','zipfile','PIL']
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
