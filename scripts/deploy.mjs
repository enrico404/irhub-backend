import { randomBytes } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { copyFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs'
import { networkInterfaces } from 'node:os'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const frontend = resolve(root, '..', 'irhub-frontend')

function fail(message) {
  console.error(message)
  process.exit(1)
}

function readEnv(path) {
  const values = {}
  const text = readFileSync(path, 'utf8')
  for (const line of text.split(/\r?\n/)) {
    const trimmed = line.trim()
    if (!trimmed || trimmed.startsWith('#')) continue
    const eq = trimmed.indexOf('=')
    if (eq === -1) continue
    const key = trimmed.slice(0, eq).trim()
    let value = trimmed.slice(eq + 1).trim()
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1)
    }
    values[key] = value
  }
  return values
}

function run(args, env) {
  const result = spawnSync('docker', args, {
    cwd: root,
    stdio: 'inherit',
    env,
    windowsHide: true,
  })
  if (result.error) {
    if (result.error.code === 'ENOENT') fail('Docker non è nel PATH.')
    fail(result.error.message)
  }
  if (result.status !== 0) process.exit(result.status ?? 1)
}

const envFile = resolve(root, '.env')
const exampleFile = resolve(root, '.env.example')

if (!existsSync(envFile)) {
  if (!existsSync(exampleFile)) fail('Manca .env.example.')
  copyFileSync(exampleFile, envFile)
  console.log('Creato .env da .env.example.')
}

if (!existsSync(resolve(frontend, 'package.json'))) {
  fail(`Manca il frontend accanto al backend: ${frontend}`)
}

function ensureAccessToken(path, values) {
  if ((values.ACCESS_TOKEN ?? '').trim()) return values
  const token = randomBytes(32).toString('hex')
  const text = readFileSync(path, 'utf8')
  const next = text.replace(/^ACCESS_TOKEN=.*$/m, `ACCESS_TOKEN=${token}`)
  if (next === text) fail('Aggiungi ACCESS_TOKEN in .env.')
  writeFileSync(path, next)
  console.log('ACCESS_TOKEN era vuota: ne ho scritta una in .env. Incollala in Impostazioni.')
  return { ...values, ACCESS_TOKEN: token }
}

function lanUrls(port) {
  const urls = []
  for (const entries of Object.values(networkInterfaces())) {
    for (const entry of entries ?? []) {
      const version = entry.family
      const v4 = version === 'IPv4' || version === 4
      if (!v4 || entry.internal) continue
      const address = entry.address
      const parts = address.split('.').map((part) => Number(part))
      const dockerBridge = parts[0] === 172 && parts[1] >= 17 && parts[1] <= 31
      if (address.startsWith('169.254.') || address.startsWith('192.168.65.') || dockerBridge) continue
      urls.push(`http://${address}:${port}`)
    }
  }
  return urls
}

const file = ensureAccessToken(envFile, readEnv(envFile))
const deployHost = (file.DEPLOY_HOST ?? '').trim()
const deployUser = (file.DEPLOY_USER ?? '').trim()
const sshPort = (file.DEPLOY_SSH_PORT ?? '22').trim() || '22'
const requested = (file.DEPLOY_NETWORK ?? '').trim().toLowerCase()

if (requested && requested !== 'host' && requested !== 'bridge') {
  fail('DEPLOY_NETWORK deve essere host, bridge, oppure vuoto.')
}

const network = requested || (deployHost ? 'host' : 'bridge')
const env = { ...process.env }

if (deployHost) {
  if (!deployUser) {
    fail('DEPLOY_HOST è impostato: aggiungi DEPLOY_USER, l’utente SSH della macchina di destinazione.')
  }
  env.DOCKER_HOST = `ssh://${deployUser}@${deployHost}:${sshPort}`
  console.log(`Deploy su ${deployUser}@${deployHost} (rete ${network}).`)
} else {
  console.log(`Deploy su questa macchina (rete ${network}).`)
}

const args = ['compose', '-f', 'compose.yaml', '-f', `compose.${network}.yaml`, 'up', '-d', '--build', '--force-recreate']
run(args, env)

const port = (file.PORT ?? '8000').trim() || '8000'
if (deployHost) {
  console.log(`Dal telefono, stessa rete Wi-Fi: http://${deployHost}:${port}`)
} else {
  console.log(`Questo computer: http://127.0.0.1:${port}`)
  const phones = lanUrls(port)
  if (phones.length > 0) {
    console.log('Dal telefono, stessa rete Wi-Fi:')
    for (const url of phones) console.log(url)
  }
}
