-- Round 3 (F): an output that is a plain feed-through of an input.  Hand answers (check without SDC):
-- "output slot_addr (8 bits) is a combinational feed-through of input jtag_addr"; q and mix are driven from
-- registers; no io row calls jtag_addr an output.
library ieee; use ieee.std_logic_1164.all;
entity r3_ft is port(clk: in std_logic; jtag_addr: in std_logic_vector(7 downto 0); d: in std_logic;
  slot_addr: out std_logic_vector(7 downto 0); q: out std_logic; mix: out std_logic); end;
architecture rtl of r3_ft is signal r: std_logic; begin
  slot_addr <= jtag_addr;
  process(clk) begin if rising_edge(clk) then r <= d; end if; end process;
  q <= r; mix <= r xor d;
end;
