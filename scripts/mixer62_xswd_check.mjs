// Node 22+. Read-only, loopback only. No signing or persistent permissions.
import { readFileSync } from 'node:fs'
import { createHash, randomBytes } from 'node:crypto'
const sha256 = value => createHash('sha256').update(value).digest('hex')
const code = readFileSync(new URL('../releases/mixer-v6.2/PrivacyMixerV62.slxc', import.meta.url))
if (sha256(code) !== 'e3250043e147a4e95e65a15192c3ab3c1a5c51e00e4a0a05aa48287d7caf19b5') {
  throw new Error('Unexpected release binary')
}
// Public "own" key of the retired contract, hashed to avoid printing addresses.
const formerOwner = 'ac6b020fc879883ff1baca3fba23ec5e0beb502d809612374aa61b77140a1eb9'
// Require a wallet that accepts the complete V1 ContractModule. The old
// split format can return an estimate even when it cannot build the module.
if (code[0] !== 1) throw new Error('Unsupported contract format')
const estimate = {deploy_contract:{
  contract:code.toString('hex'), invoke:{max_gas:10000000,deposits:{}}
}}
const id = randomBytes(32).toString('hex')
const permissions = ['get_version','get_network','get_address','is_online','get_topoheight','estimate_fees']
const ws = new WebSocket('ws://127.0.0.1:44325/xswd')
const results = {}
let step = 0
let done = false
function finish(error) {
  if (done) return
  done = true
  clearTimeout(timer)
  if (error) {
    console.error(error)
    process.exitCode = 1
  }
  ws.close()
}
const timer = setTimeout(() => finish('Genesix approval timed out'), 120000)
ws.onopen = () => ws.send(JSON.stringify({
  id, name:'XelisVault Local Check', url:null, permissions,
  description:'Read-only check of wallet version, public address, network and sync status. Estimate deployment fees only. No signing.'
}))
ws.onerror = () => finish('Local XSWD connection failed')
ws.onclose = () => finish('Genesix closed the session')
ws.onmessage = event => {
  if (done) return
  try {
    const msg = JSON.parse(event.data)
    if (msg.error) return finish((permissions[step-1] ?? 'registration') + ' RPC error ' + msg.error.code)
    if (!step) {
      if (msg.result?.success !== true) return finish('Registration failed')
    } else {
      if (msg.id !== step) return
      results[permissions[step-1]] = msg.result
    }
    if (step === 1) {
      console.log('Wallet version:', String(results.get_version).slice(0,40))
      if (String(results.get_version).includes('57b9d2e')) {
        return finish('This wallet misreads V1 entry parameters. Skipping fee estimate.')
      }
    }
    if (step === permissions.length - 1) {
      const a = results.get_address?.address ?? results.get_address
      if (typeof a !== 'string' || typeof results.is_online !== 'boolean' ||
          !Number.isSafeInteger(results.get_topoheight)) return finish('Unexpected wallet response')
      console.log(JSON.stringify({matchesFormerOwner:sha256(a) === formerOwner,
        network:results.get_network, address:a.slice(0,10)+'…'+a.slice(-6),
        online:results.is_online, topoheight:results.get_topoheight}))
    }
    if (step < permissions.length) {
      const method = 'wallet.' + permissions[step++]
      const params = method === 'wallet.estimate_fees' ? estimate : undefined
      ws.send(JSON.stringify({jsonrpc:'2.0', id:step, method, params}))
      return
    }
    if (!Number.isSafeInteger(results.estimate_fees) || results.estimate_fees < 0) return finish('Invalid fee')
    console.log(JSON.stringify({feeAtomic:results.estimate_fees}))
    finish()
  } catch { finish('Invalid response from local wallet') }
}
