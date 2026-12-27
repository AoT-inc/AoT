// Runs openPlotEnd() of the real aot-map-popup.js in node against a minimal fake DOM
// and prints one JSON line: the request the plot-end dialog submits in each scenario.
const vm = require('vm');
const fs = require('fs');
const el0 = () => ({ style: {}, setAttribute() {}, appendChild() {}, addEventListener() {},
                     classList: { add() {}, remove() {} } });
const win = {
  _: (s) => s, addEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }),
  document: { addEventListener() {}, createElement: el0, querySelector: () => null,
              querySelectorAll: () => [], getElementById: () => null, head: el0(), body: el0(),
              documentElement: el0() },
  navigator: { userAgent: '' },
};
win.window = win;
const sandbox = Object.assign({ console }, win, { window: win });
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8'), sandbox);
const P = win.AoTMapPopup;

function selectedValue(html) {
  const sel = /<select[^>]*aot-pe-prog[^>]*>([\s\S]*?)<\/select>/.exec(html)[1];
  const opts = [...sel.matchAll(/<option value="([^"]*)"( selected)?/g)];
  return (opts.find((m) => m[2]) || opts[0])[1];
}
function run({ mode, choices, program, choose }) {
  let els = null, mkHtml = '';
  const make = () => ({ value: '', style: {}, handlers: {},
                        addEventListener(t, f) { this.handlers[t] = f; } });
  const radio = Object.assign(make(), { value: 'none' });
  const root = {
    querySelector(sel) {
      if (sel.indexOf('aot-pe-next"]:checked') >= 0) return radio;
      return (els[sel] = els[sel] || make());
    },
    querySelectorAll: () => [radio],
  };
  const shell = (html) => {
    mkHtml = html; els = {};
    root.querySelector('.aot-pe-prog').value = selectedValue(html);
    root.querySelector('.aot-pe-end').value = '2026-06-30';
    return { getElement: () => root, remove() {} };
  };
  let sent = null;
  const plot = { unique_id: 'p1', kind: 'vegetation', subject: 's', program_choices: choices };
  if (program) plot.program = program;
  P.openPlotEnd({ shell, plot, submit: (url, body) => { sent = { url, body }; } });
  radio.value = mode;
  radio.handlers.change();
  if (choose !== undefined) els['.aot-pe-prog'].value = choose;
  els['.aot-pe-ok'].handlers.click.call(els['.aot-pe-ok']);
  return sent;
}

const LIST = [{ unique_id: 'prog-a', name: 'A' }, { unique_id: 'prog-b', name: 'B' }];
const A = { unique_id: 'prog-a', name: 'A' };
console.log(JSON.stringify({
  unchanged: run({ mode: 'next', choices: LIST, program: A }),
  switched: run({ mode: 'next', choices: LIST, program: A, choose: 'prog-b' }),
  cleared: run({ mode: 'next', choices: LIST, program: A, choose: '' }),
  listFailed: run({ mode: 'next', choices: [], program: A }),
  noProgram: run({ mode: 'next', choices: LIST, program: null }),
  rest: run({ mode: 'rest', choices: LIST, program: A }),
  leaveEmpty: run({ mode: 'none', choices: LIST, program: A }),
}));
