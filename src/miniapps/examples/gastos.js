function saldar(saldos) {
  const deben = saldos.filter(s => s.saldo < -0.005).map(s => ({ ...s, saldo: -s.saldo }));
  const cobran = saldos.filter(s => s.saldo > 0.005).map(s => ({ ...s }));
  const pagos = [];
  while (deben.length && cobran.length) {
    const d = deben[0], c = cobran[0], cuanto = Math.min(d.saldo, c.saldo);
    pagos.push({ id: `${d.id}-${c.id}`, de: d.nombre, a: c.nombre, deId: d.id, aId: c.id, cuanto });
    d.saldo -= cuanto; c.saldo -= cuanto;
    if (d.saldo < 0.005) deben.shift();
    if (c.saldo < 0.005) cobran.shift();
  }
  return pagos;
}
function Gastos() {
  const gente = useList('gente');
  const gastos = useList('gastos', { order: 'newest' });
  const [tab, setTab] = useState('Gastos');
  const nombre = id => gente.get(id)?.nombre || 'Alguien';
  const reales = gastos.filter(g => !g.pago);
  const total = sum(reales, 'importe');
  const saldos = gente.map(p => {
    const pagado = sum(gastos.filter(g => g.quien === p.id), 'importe');
    const toca = sum(gastos, g => { const entre = g.entre?.length ? g.entre : gente.map(x => x.id); return entre.includes(p.id) ? g.importe / entre.length : 0; });
    return { id: p.id, nombre: p.nombre, pagado, saldo: pagado - toca };
  });
  const pagos = saldar(saldos);
  const opciones = gente.map(p => ({ value: p.id, label: p.nombre }));
  const campos = [
    { name: 'que', label: 'En qué', required: true, placeholder: 'Gasolina' },
    { name: 'importe', label: 'Importe', type: 'money', required: true, min: 0.01 },
    { name: 'quien', label: 'Paga', type: 'choice', options: opciones, required: true, default: gente[0]?.id },
  ];
  const cambiar = async g => { const r = await askFor(g.que, campos, { value: g }); if (r) gastos.update(g, r); };
  return html`
    <App title="Gastos del viaje" summary=${gastos.length ? `${money(total)} entre ${gente.length}` : 'Sin gastos'} tabs=${['Gastos', 'Cuentas', 'Gente']} tab=${tab} onTab=${setTab}>
      ${tab === 'Gente' || gente.length < 2 ? html`
        <Section title="Quién va" count=${gente.length}>
          <List of=${gente} empty="Añade a los que vais" item=${p => html`<Item title=${p.nombre} onEdit=${async () => { const r = await askFor('Nombre', [{ name: 'nombre', label: 'Nombre', required: true }], { value: p }); if (r) gente.update(p, r); }} onRemove=${gastos.some(g => g.quien === p.id) ? undefined : () => gente.remove(p)} />`} />
          <Add placeholder="Nombre" onAdd=${t => gente.add({ nombre: t })} />
        </Section>` : tab === 'Gastos' ? html`
        <Form fields=${campos} save="Añadir gasto" onSave=${o => gastos.add(o)} />
        <List of=${gastos} limit=${40} empty="Todavía sin gastos" item=${g => html`<Item title=${g.que} detail=${`${nombre(g.quien)}, ${day(g.at, 'short')}`} after=${money(g.importe)} onEdit=${g.pago ? undefined : () => cambiar(g)} onRemove=${() => gastos.remove(g)} />`} />` : html`
        <Big value=${money(total)} label="en total" detail=${gente.length ? `${money(total / gente.length)} por persona` : ''} />
        <Section title="Para quedar en paz">
          <List of=${pagos} empty="Nadie debe nada" item=${p => html`<Item title=${`${p.de} a ${p.a}`} after=${html`<Row tight><b>${money(p.cuanto)}</b><Button small onClick=${() => gastos.add({ que: `${p.de} paga a ${p.a}`, importe: p.cuanto, quien: p.deId, entre: [p.aId], pago: true })}>Pagado</Button></Row>`} />`} />
        </Section>
        <Section title="Cada uno">
          <Table of=${saldos} columns=${[{ key: 'nombre', label: 'Nombre' }, { key: 'pagado', label: 'Ha pagado', type: 'money' }, { key: 'saldo', label: 'Saldo', type: 'money' }]} />
        </Section>`}
    </App>`;
}
run(Gastos);
