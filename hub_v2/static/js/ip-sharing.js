/* The page polls saved facts; game reads and treaty changes remain explicit POSTs. */
window.ipSharingPanel = function () {
  return {
    tab: 'all', search: '', world: '', counts: {active: 0, pending: 0, attention: 0},
    requesting: false, syncing: false, limited: false, syncLabel: 'Revisão semestral', connectionError: false, hasRecords: false,
    _timer: null, _lastSync: 0, _operations: {}, _destroyed: false, _writing: false, _beforeSwap: null, _pendingWrites: [], _root: null, _results: null, _needsSync: false,
    init() {
      this._root = this.$el;
      this._beforeSwap = event => {
        if (event.detail.target === this._results && !this._writing && this.paused()) event.detail.shouldSwap = false;
      };
      document.body.addEventListener('htmx:beforeSwap', this._beforeSwap);
      this.$nextTick(() => {
        if (this._destroyed) return;
        this._results = this.$refs.results;
        this.readMetadata();
        if (this._root.dataset.manage === '1') this.sync(false);
        this.schedule();
      });
    },
    destroy() {
      this._destroyed = true;
      clearTimeout(this._timer);
      document.body.removeEventListener('htmx:beforeSwap', this._beforeSwap);
      this._pendingWrites = [];
    },
    normalize(value) { return String(value || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase(); },
    matches(data) {
      return (this.tab === 'all' || data.category === this.tab) && (!this.world || data.world === this.world)
        && this.normalize(data.search).includes(this.normalize(this.search));
    },
    visibleCount() { return [...(this._results?.querySelectorAll('[data-share-row]') || [])].filter(row => this.matches(row.dataset)).length; },
    readMetadata() {
      const node = this._results.querySelector('#ip-share-metadata');
      if (!node) return;
      let data;
      try { data = JSON.parse(node.textContent); } catch { return; }
      this.counts = data.counts;
      this.syncing = !!data.busy;
      this.limited = !!data.limited;
      this.syncLabel = data.label || 'Revisão semestral';
      this.hasRecords = data.total > 0;
      const completed = {cancel:'Acordo desfeito no jogo.', decline:'Pedido recusado no jogo.',
        accept:'Partilha aceita e confirmada no jogo.', invite:'Pedido enviado e confirmado no jogo.',
        close:'Acordos fechados e confirmados no jogo.'};
      for (const operation of data.operations || []) {
        const previous = this._operations[operation.id];
        if (previous && previous !== operation.status && ['queued','running','scheduled'].includes(previous)
            && operation.mode !== 'read' && ['finished','error'].includes(operation.status)) {
          this._needsSync = true;
          window.dispatchEvent(new CustomEvent('toast', {detail:{
            type:operation.status === 'finished' ? 'success' : 'warning',
            message:operation.status === 'finished' ? completed[operation.mode]
              : operation.mode === 'close' ? 'Alguns acordos não fecharam. O motivo aparece em cada par.'
              : 'A ação não foi concluída. Confira o estado do acordo antes de tentar novamente.'
          }}));
        }
        this._operations[operation.id] = operation.status;
      }
    },
    paused() {
      const dialog = document.querySelector('[x-data="confirmDialog()"]');
      return document.visibilityState !== 'visible'
        || this._results.querySelector('[data-ip-menu-open="true"]')
        || this._results.contains(document.activeElement)
        || (dialog && dialog.getClientRects().length > 0);
    },
    schedule() {
      clearTimeout(this._timer);
      if (this._destroyed) return;
      this._timer = setTimeout(() => this.tick(), this.syncing ? 3000 : 15000);
    },
    async send(method, values) {
      if (this.requesting || this._destroyed || !this._root.isConnected) return;
      this.requesting = true;
      this._writing = method === 'POST' && values?.mode !== 'sync';
      const url = this._root.dataset.url + (method === 'GET' ? '?panel=1' : '');
      try {
        await htmx.ajax(method, url, {source:this._root, target:this._results, swap:'innerHTML', values:values || {}});
        if (!this._destroyed) { this.connectionError = false; this.readMetadata(); }
      } catch {
        if (!this._destroyed) this.connectionError = true;
      } finally {
        if (!this._destroyed) {
          this.requesting = false;
          this._writing = false;
          const next = this._pendingWrites.shift();
          if (next) this.send('POST', next);
          else if (this._needsSync && this._root.dataset.manage === '1') { this._needsSync = false; this.sync(false); }
          else this.schedule();
        }
      }
    },
    sync(manual) {
      if (this._root.dataset.manage !== '1') return this.send('GET');
      this._lastSync = Date.now();
      return this.send('POST', {mode:'sync', force:manual ? '1' : '0', manual:manual ? '1' : '0'});
    },
    async tick() {
      if (this.paused() || this.requesting) return this.schedule();
      await this.send('GET');
    },
    chooseAction(element) {
      const data = {...element.dataset};
      const root = this._root;
      const labels = {cancel:'Desfazer acordo', decline:'Recusar pedido', accept:'Aceitar partilha', invite:'Propor partilha', close:'Fechar os que faltam'};
      const message = data.mode === 'cancel'
        ? `Desfazer o acordo de partilha de IP entre ${data.players}? A remoção será confirmada no jogo.`
        : data.mode === 'decline' ? `Recusar o pedido de partilha entre ${data.players}?`
        : data.mode === 'close' ? `Fechar ${data.players}? Cada conta envia ou aceita o pedido no jogo, uma de cada vez.`
        : `Confirmar a partilha entre ${data.players}? O acordo restringe interações de frotas no jogo.`;
      window.dispatchEvent(new CustomEvent('confirm', {detail:{
        title:labels[data.mode], message, confirmLabel:labels[data.mode],
        style:['cancel','decline'].includes(data.mode) ? 'danger' : 'primary',
        onConfirm:() => {
          if (!root.isConnected) return;
          const values = data.mode === 'close' ? {mode:'close', server:data.server}
            : {mode:data.mode, game_account:data.source, target:data.target || '', peer_id:data.peer || ''};
          if (this.requesting) this._pendingWrites.push(values);
          else this.send('POST', values);
        }
      }}));
    }
  };
};
