function HaceCuanto() {
  const cosas = useList('cosas');
  const veces = useList('veces', { order: 'newest' });
  const [abierta, setAbierta] = useState(null);
  const filas = cosas.map(c => {
    const suyas = veces.filter(v => v.cosa === c.id);
    const dias = suyas[0] ? daysBetween(suyas[0].at, now()) : null;
    return { ...c, suyas, dias, tarde: !!c.cada && (dias === null || dias >= c.cada) };
  });
  const orden = sortBy(filas, f => f.cada && f.dias !== null ? f.dias / f.cada : f.tarde ? 1 : 0, true);
  const tocan = filas.filter(f => f.tarde).length;
  const una = filas.find(f => f.id === abierta);
  const hecho = c => { veces.add({ cosa: c.id }); if (c.cada) remind('cosa-' + c.id, { at: addDays(now(), c.cada), text: `Due: ${c.nombre}` }); };
  const editar = async c => { const r = await askFor(c.nombre, [{ name: 'nombre', label: 'What', required: true }, { name: 'cada', label: 'Every how many days', type: 'number', min: 1 }], { value: c }); if (r) cosas.update(c, r); };
  return html`
    <App title="How long ago" summary=${tocan ? plural(tocan, 'is due', 'are due') : 'All up to date'}>
      <List of=${orden} empty="Add something you do now and then" item=${c => html`
        <Item title=${c.nombre} on=${c.tarde}
          detail=${c.suyas[0] ? ago(c.suyas[0].at) + (c.cada ? `, every ${plural(c.cada, 'day', 'days')}` : '') : 'Never yet'}
          after=${html`<Button small icon="check" onClick=${() => hecho(c)}>Done</Button>`}
          onClick=${() => setAbierta(c.id)} />`} />
      <Form inline save="Add" onSave=${o => cosas.add(o)} fields=${[{ name: 'nombre', label: 'What', required: true, placeholder: 'Change the sheets' }, { name: 'cada', label: 'Every (days)', type: 'number', min: 1 }]} />
      <Dialog title=${una ? una.nombre : ''} open=${!!una} onClose=${() => setAbierta(null)} actions=${una && html`<Button danger quiet sure="Remove it with its dates?" onClick=${() => { veces.remove(una.suyas); cosas.remove(una); setAbierta(null); }}>Remove</Button><Button onClick=${() => editar(una)}>Edit</Button>`}>
        ${una && html`<${Fragment}>
          ${una.suyas.length > 1 && html`<Facts items=${[{ label: 'On average, every', value: plural(Math.round(daysBetween(una.suyas[una.suyas.length - 1].at, una.suyas[0].at) / (una.suyas.length - 1)), 'day', 'days') }, { label: 'Times', value: una.suyas.length }]} />`}
          <List of=${una.suyas} limit=${8} empty="Never yet" item=${v => html`<Item title=${day(v.at)} detail=${ago(v.at)} onRemove=${() => veces.remove(v)} />`} />
        </${Fragment}>`}
      </Dialog>
    </App>`;
}
run(HaceCuanto);
