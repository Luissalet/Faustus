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
  const [tab, setTab] = useState('Expenses');
  const nombre = id => gente.get(id)?.nombre || 'Someone';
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
    { name: 'que', label: 'What for', required: true, placeholder: 'Petrol' },
    { name: 'importe', label: 'Amount', type: 'money', required: true, min: 0.01 },
    { name: 'quien', label: 'Paid by', type: 'choice', options: opciones, required: true, default: gente[0]?.id },
  ];
  const cambiar = async g => { const r = await askFor(g.que, campos, { value: g }); if (r) gastos.update(g, r); };
  return html`
    <App title="Trip expenses" summary=${gastos.length ? `${money(total)} between ${gente.length}` : 'No expenses'} tabs=${['Expenses', 'Accounts', 'People']} tab=${tab} onTab=${setTab}>
      ${tab === 'People' || gente.length < 2 ? html`
        <Section title="Who is going" count=${gente.length}>
          <List of=${gente} empty="Add who is going" item=${p => html`<Item title=${p.nombre} onEdit=${async () => { const r = await askFor('Name', [{ name: 'nombre', label: 'Name', required: true }], { value: p }); if (r) gente.update(p, r); }} onRemove=${gastos.some(g => g.quien === p.id) ? undefined : () => gente.remove(p)} />`} />
          <Add placeholder="Name" onAdd=${t => gente.add({ nombre: t })} />
        </Section>` : tab === 'Expenses' ? html`
        <Form fields=${campos} save="Add expense" onSave=${o => gastos.add(o)} />
        <List of=${gastos} limit=${40} empty="No expenses yet" item=${g => html`<Item title=${g.que} detail=${`${nombre(g.quien)}, ${day(g.at, 'short')}`} after=${money(g.importe)} onEdit=${g.pago ? undefined : () => cambiar(g)} onRemove=${() => gastos.remove(g)} />`} />` : html`
        <Big value=${money(total)} label="in total" detail=${gente.length ? `${money(total / gente.length)} each` : ''} />
        <Section title="To settle up">
          <List of=${pagos} empty="Nobody owes anything" item=${p => html`<Item title=${`${p.de} to ${p.a}`} after=${html`<Row tight><b>${money(p.cuanto)}</b><Button small onClick=${() => gastos.add({ que: `${p.de} pays ${p.a}`, importe: p.cuanto, quien: p.deId, entre: [p.aId], pago: true })}>Paid</Button></Row>`} />`} />
        </Section>
        <Section title="Each one">
          <Table of=${saldos} columns=${[{ key: 'nombre', label: 'Name' }, { key: 'pagado', label: 'Has paid', type: 'money' }, { key: 'saldo', label: 'Balance', type: 'money' }]} />
        </Section>`}
    </App>`;
}
run(Gastos);
