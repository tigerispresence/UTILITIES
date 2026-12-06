-- Round 3 (L): an internally generated reset.  Hand answer: mgr_rst = jtag_rst or req_reg -> resets lists
-- mgr_rst (async high, 4 flops) driven by logic, from jtag_rst (port) and req_reg (register).
library ieee; use ieee.std_logic_1164.all;
entity r3_intrst is port(clk, jtag_rst, d, sw: in std_logic; q: out std_logic_vector(3 downto 0)); end;
architecture rtl of r3_intrst is signal mgr_rst, req: std_logic; signal r: std_logic_vector(3 downto 0); begin
  mgr_rst <= jtag_rst or req;
  process(clk) begin if rising_edge(clk) then req <= sw; end if; end process;
  process(clk, mgr_rst) begin
    if mgr_rst = '1' then r <= (others => '0');
    elsif rising_edge(clk) then r <= r(2 downto 0) & d; end if;
  end process;
  q <= r;
end;
