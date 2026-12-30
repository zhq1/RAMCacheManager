//! XDR 编解码（NFSv3 线协议使用，大端）。

pub struct Reader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> Reader<'a> {
    pub fn new(buf: &'a [u8]) -> Reader<'a> {
        Reader { buf, pos: 0 }
    }

    pub fn pos(&self) -> usize {
        self.pos
    }

    pub fn remaining(&self) -> usize {
        self.buf.len().saturating_sub(self.pos)
    }

    pub fn u32(&mut self) -> Result<u32, ()> {
        if self.pos + 4 > self.buf.len() {
            return Err(());
        }
        let v = u32::from_be_bytes([self.buf[self.pos], self.buf[self.pos + 1], self.buf[self.pos + 2], self.buf[self.pos + 3]]);
        self.pos += 4;
        Ok(v)
    }

    pub fn u64(&mut self) -> Result<u64, ()> {
        if self.pos + 8 > self.buf.len() {
            return Err(());
        }
        let mut b = [0u8; 8];
        b.copy_from_slice(&self.buf[self.pos..self.pos + 8]);
        self.pos += 8;
        Ok(u64::from_be_bytes(b))
    }

    /// 变长 opaque：返回零拷贝切片（WRITE 大块数据直接引用请求缓冲）。
    pub fn opaque(&mut self) -> Result<&'a [u8], ()> {
        let n = self.u32()? as usize;
        if self.pos + n > self.buf.len() {
            return Err(());
        }
        let out = &self.buf[self.pos..self.pos + n];
        let pad = (4 - (n & 3)) & 3;
        if self.pos + n + pad > self.buf.len() {
            return Err(());
        }
        self.pos += n + pad;
        Ok(out)
    }

    pub fn skip(&mut self, n: usize) -> Result<(), ()> {
        if self.pos + n > self.buf.len() {
            return Err(());
        }
        self.pos += n;
        Ok(())
    }
}

pub fn put_u32(out: &mut Vec<u8>, v: u32) {
    out.extend_from_slice(&v.to_be_bytes());
}

pub fn put_u64(out: &mut Vec<u8>, v: u64) {
    out.extend_from_slice(&v.to_be_bytes());
}

pub fn put_opaque(out: &mut Vec<u8>, b: &[u8]) {
    put_u32(out, b.len() as u32);
    out.extend_from_slice(b);
    let pad = (4 - (b.len() & 3)) & 3;
    if pad > 0 {
        out.extend_from_slice(&[0u8; 3][..pad]);
    }
}

pub fn pad4(n: usize) -> usize {
    (4 - (n & 3)) & 3
}

pub fn get_u32(buf: &[u8], off: usize) -> Option<u32> {
    if off + 4 > buf.len() {
        return None;
    }
    Some(u32::from_be_bytes([buf[off], buf[off + 1], buf[off + 2], buf[off + 3]]))
}
