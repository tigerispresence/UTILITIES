-- Round 3 (B): an entity whose source is missing (direct entity instantiation) and a component without an
-- entity.  Hand answers: cdc_bit_sync: clk in, din in, dout out (guessed: s_q has no other driver and is
-- read); sync_comp: directions from the component declaration (spare out although nothing reads it).
library ieee; use ieee.std_logic_1164.all;
entity r3_bb is port(clk_a, clk_b, d: in std_logic; q, q2: out std_logic); end;
architecture rtl of r3_bb is
  component sync_comp port(clk: in std_logic; din: in std_logic; dout: out std_logic; spare: out std_logic);
  end component;
  signal a_q, s_q, s2, sp : std_logic;
begin
  process(clk_a) begin if rising_edge(clk_a) then a_q <= d; end if; end process;
  u_sync: entity work.cdc_bit_sync port map (clk => clk_b, din => a_q, dout => s_q);
  u_comp: sync_comp port map (clk => clk_b, din => a_q, dout => s2, spare => sp);
  process(clk_b) begin if rising_edge(clk_b) then q <= s_q; q2 <= s2; end if; end process;
end;
