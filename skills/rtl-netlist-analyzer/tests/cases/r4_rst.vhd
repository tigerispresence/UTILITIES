-- Round 4 (F15): async + sync reset on the same flops, and a reset style chosen by a generic.
-- SYNC_RESET=1: arst <= '0' (async reset tied inactive, not counted), srst = rst_i sync high on 4 flops.
-- SYNC_RESET=0: arst = rst_i async high 4, srst tied inactive.  Port srst2: async arst2 + sync srst2 on p (4).
library ieee; use ieee.std_logic_1164.all;
entity r4_rst is generic (SYNC_RESET : integer := 1);
  port (clk, rst_i, arst2, srst2 : in std_logic; d : in std_logic_vector(3 downto 0); q, p : out std_logic_vector(3 downto 0)); end;
architecture rtl of r4_rst is signal arst, srst : std_logic; begin
  SR : if SYNC_RESET = 1 generate srst <= rst_i; arst <= '0'; end generate;
  AR : if SYNC_RESET = 0 generate srst <= '0'; arst <= rst_i; end generate;
  process (clk, arst) begin
    if arst = '1' then q <= (others => '0');
    elsif rising_edge(clk) then
      if srst = '1' then q <= (others => '0'); else q <= d; end if;
    end if;
  end process;
  process (clk, arst2) begin
    if arst2 = '1' then p <= (others => '0');
    elsif rising_edge(clk) then
      if srst2 = '1' then p <= (others => '0'); else p <= d; end if;
    end if;
  end process;
end;
