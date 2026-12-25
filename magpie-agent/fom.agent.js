// The gateway supplies the key at runtime. The FoM file stores no credentials.
export const agent = {
  id: 'fom', name: 'FoM Desktop', bin: 'fom', dir: '~/.fom',
  config: '~/.fom/magpie.json', model: 'model', prefix: '',
  icon: 'data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAzMiAzMiI+PHJlY3Qgd2lkdGg9IjMyIiBoZWlnaHQ9IjMyIiByeD0iNyIgZmlsbD0iIzE0MmEyYSIvPjxwYXRoIGZpbGw9IiM4M2U2Y2UiIGQ9Ik0zIDIzIDEyIDZIMjlMMjYgMTJIMTZMOSAyM1pNMTIgMjMgMTcuNSAxNUgyNEwxOCAyNSAxMCAyOVoiLz48L3N2Zz4=',
  notice: 'FoM Desktop 新对话选择「跟随 Magpie」。已有对话保留原模型。'
}
export function connect({gateway}) {
  return {api_base:gateway.v1, enabled:true}
}
