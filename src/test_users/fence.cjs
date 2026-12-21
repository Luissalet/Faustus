// The Node half of fence.py: loaded with --require, refuses calls to the rest of the family.
const net = require('node:net');
const own = new Set((process.env.TEST_USERS_PORTS || '').split(',').filter(Boolean).map(Number));
const near = (host) => {
  const name = String(host || 'localhost').replace(/^\[|\]$/g, '').replace(/^::ffff:/, '').toLowerCase();
  return /^(localhost|0\.0\.0\.0|::1?|127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|f[cd]|fe80)/.test(name) || /\.(local|lan|localhost)$/.test(name);
};
if (own.size) {
  const connect = net.Socket.prototype.connect;
  net.Socket.prototype.connect = function (...args) {
    const first = Array.isArray(args[0]) ? args[0][0] : args[0];
    const options = typeof first === 'object' && first ? first : { port: first, host: typeof args[1] === 'string' ? args[1] : undefined };
    const port = Number(options.port);
    if (!options.path && port && !own.has(port) && port < 32768 && port !== 53 && near(options.host)) {
      const error = Object.assign(new Error('connect ECONNREFUSED: outside the fence of this test instance'), { code: 'ECONNREFUSED', errno: -111, syscall: 'connect', port });
      process.nextTick(() => this.destroy(error));
      return this;
    }
    return connect.apply(this, args);
  };
}
