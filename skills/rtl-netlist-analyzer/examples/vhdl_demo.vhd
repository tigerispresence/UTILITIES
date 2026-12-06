-- Small VHDL example: a loadable counter in clk_a, a 2-FF synchronizer into clk_b, and a 4-bit
-- register leaf instantiated twice.  Expected results: examples/vhdl_demo.expected.txt;
-- bus-level schematic: examples/vhdl_demo.schematic.json.
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity demo_reg is
  generic (W : positive := 4);
  port (clk, rst_n : in std_logic; d : in std_logic_vector(W-1 downto 0);
        q : out std_logic_vector(W-1 downto 0));
end entity;

architecture rtl of demo_reg is
begin
  process (clk, rst_n)
  begin
    if rst_n = '0' then
      q <= (others => '0');
    elsif rising_edge(clk) then
      q <= d;
    end if;
  end process;
end architecture;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity vhdl_demo is
  port (clk_a, clk_b, rst_n, load : in std_logic;
        din   : in  std_logic_vector(7 downto 0);
        cnt_o : out std_logic_vector(7 downto 0);
        flag_b : out std_logic;
        lo_o, hi_o : out std_logic_vector(3 downto 0));
end entity;

architecture rtl of vhdl_demo is
  signal cnt : unsigned(7 downto 0);
  signal meta, sync : std_logic;
begin
  p_cnt : process (clk_a, rst_n)
  begin
    if rst_n = '0' then
      cnt <= (others => '0');
    elsif rising_edge(clk_a) then
      if load = '1' then
        cnt <= unsigned(din);
      else
        cnt <= cnt + 1;
      end if;
    end if;
  end process;
  cnt_o <= std_logic_vector(cnt);

  p_sync : process (clk_b)
  begin
    if rising_edge(clk_b) then
      meta <= cnt(7);
      sync <= meta;
    end if;
  end process;
  flag_b <= sync;

  u_lo : entity work.demo_reg port map (clk => clk_a, rst_n => rst_n, d => std_logic_vector(cnt(3 downto 0)), q => lo_o);
  u_hi : entity work.demo_reg generic map (W => 4)
    port map (clk_a, rst_n, std_logic_vector(cnt(7 downto 4)), hi_o);
end architecture;
