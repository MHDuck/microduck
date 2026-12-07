// Local emulator inspection helper. Pass a JavaScript file, never credentials on the command line.
const fs = require('node:fs');
(async () => {
  const pages = await (await fetch('http://127.0.0.1:9222/json')).json();
  const ws = new WebSocket(pages[0].webSocketDebuggerUrl);
  await new Promise((r,j) => { ws.onopen = r; ws.onerror = j; });
  ws.onmessage = event => {
    const value = JSON.parse(event.data);
    if (value.id === 1) { console.log(JSON.stringify(value.result)); ws.close(); }
  };
  ws.send(JSON.stringify({id:1,method:'Runtime.evaluate',params:{expression:fs.readFileSync(process.argv[2],'utf8'),returnByValue:true,awaitPromise:true}}));
})().catch(e => { console.error(e); process.exit(1); });
